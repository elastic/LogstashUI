#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""A policy sync must not overwrite host pipelines without an admin's approval."""

from PipelineManager.models import ApiKey, Connection, Pipeline, Policy

from unittest.mock import patch
import json
import pytest

API_KEY = 'test_api_key_hold'


@pytest.fixture
def policy(db):
    return Policy.objects.create(
        name='Hold Policy',
        settings_path='/etc/logstash/',
        logs_path='/var/log/logstash',
        binary_path='/usr/share/logstash/bin',
        logstash_yml='http.host: "0.0.0.0"',
        jvm_options='-Xms1g',
        log4j2_properties='logger.logstash.name = logstash',
        keystore_password='test_password',
        current_revision_number=1,
    )


@pytest.fixture
def agent(policy):
    connection = Connection.objects.create(
        name='hold-agent', connection_type='AGENT', host='agent.example.com',
        agent_id='hold-001', is_active=True, policy=policy,
    )
    ApiKey.objects.create(connection=connection, api_key=API_KEY)
    return connection


@pytest.fixture
def fetch(client, agent):
    """Request config changes as an out-of-date agent with the given pipelines."""
    def _fetch(pipelines, **extra):
        response = client.post(
            '/ConnectionManager/GetConfigChanges/',
            data=json.dumps({
                'connection_id': agent.id,
                'logstash_yml_hash': 'host-version',
                'keystore': {'HOST_KEY': 'hash'},
                'pipelines': {name: {'config_hash': value} for name, value in pipelines.items()},
                **extra,
            }),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'ApiKey {API_KEY}',
        )
        assert response.status_code == 200
        return response.json()
    return _fetch


@pytest.fixture
def check_in(client, agent):
    def _check_in(revision):
        response = client.post(
            '/ConnectionManager/CheckIn/',
            data=json.dumps({'connection_id': agent.id, 'revision_number': revision}),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'ApiKey {API_KEY}',
        )
        assert response.status_code == 200
        return response.json()
    return _check_in


@pytest.fixture
def approve(authenticated_client, agent):
    def _approve(*pipelines, connection_id=None):
        return authenticated_client.post('/ConnectionManager/ApprovePipelineOverwrite/', {
            'connection_id': connection_id or agent.id, 'pipelines': list(pipelines),
        })
    return _approve


def hold_of(agent):
    agent.refresh_from_db()
    return agent.pipeline_hold


class TestHold:
    def test_existing_pipeline_holds_every_change(self, fetch, agent):
        data = fetch({'example': ''})

        # success must be false: agents mark the revision as applied otherwise.
        assert data['success'] is False
        assert data['held'] is True
        assert data['pipelines'] == ['example']
        assert 'example' in data['message']
        assert not {'changes', 'snmp_changes', 'current_revision'} & set(data)
        assert hold_of(agent) == {'pipelines': ['example'], 'approved': False, 'delivered': False}

    def test_same_name_as_policy_pipeline_is_held(self, fetch, policy):
        Pipeline.objects.create(policy=policy, name='example', lscl='input {} output {}')

        assert fetch({'example': ''})['held'] is True

    def test_hold_repeats_until_approved(self, fetch, check_in, agent):
        for _ in range(3):
            check_in(0)
            assert fetch({'example': ''})['held'] is True
        assert hold_of(agent)['pipelines'] == ['example']

    def test_mixed_host_lists_only_unowned_pipelines(self, fetch):
        assert fetch({'owned': 'hash', 'b': '', 'a': ''})['pipelines'] == ['a', 'b']

    def test_host_without_pipelines_is_not_held(self, fetch, agent):
        data = fetch({})

        assert data['success'] is True
        assert data['changes']['logstash_yml']
        assert hold_of(agent) is None

    def test_agent_owned_pipelines_are_not_held(self, fetch, agent):
        data = fetch({'old': 'hash'})

        assert data['changes']['pipelines']['delete'] == ['old']
        assert hold_of(agent) is None

    def test_managed_agent_is_held(self, fetch, policy):
        Policy.objects.filter(pk=policy.pk).update(policy_type=Policy.PolicyType.MANAGED)

        assert fetch({'example': ''})['held'] is True

    def test_simulate_agent_is_not_held(self, fetch, policy, agent):
        Policy.objects.filter(pk=policy.pk).update(policy_type=Policy.PolicyType.SIMULATE)

        assert fetch({'slot1-filter1': ''})['success'] is True
        assert hold_of(agent) is None

    def test_removing_the_files_clears_the_hold(self, fetch, agent):
        fetch({'example': ''})

        assert fetch({})['success'] is True
        assert hold_of(agent) is None


class TestApproval:
    def test_approved_changes_are_sent(self, fetch, approve, agent):
        fetch({'example': ''})
        assert approve('example').json() == {'success': True}

        data = fetch({'example': ''})

        assert data['success'] is True
        assert data['changes']['pipelines']['delete'] == ['example']
        assert data['changes']['logstash_yml']

    def test_same_name_is_overwritten_after_approval(self, fetch, approve, policy):
        Pipeline.objects.create(policy=policy, name='example', lscl='input {} output {}')
        fetch({'example': ''})
        approve('example')

        changes = fetch({'example': ''})['changes']['pipelines']
        assert list(changes['set']) == ['example']
        assert changes['delete'] == []

    def test_approval_survives_retries_until_applied(self, fetch, check_in, approve, agent):
        """A Logstash version download takes several fetches before the apply."""
        fetch({'example': ''})
        approve('example')
        for _ in range(3):
            check_in(0)
            assert fetch({'example': ''})['success'] is True

        check_in(1)
        assert hold_of(agent) is None

    def test_approval_is_used_once(self, fetch, check_in, approve):
        fetch({'example': ''})
        approve('example')
        fetch({'example': ''})
        check_in(1)

        assert fetch({'example': ''})['held'] is True

    def test_unused_approval_is_kept_at_same_revision(self, fetch, check_in, approve):
        """SNMP and runtime changes trigger a fetch without a new revision."""
        fetch({'example': ''})
        approve('example')
        check_in(1)

        assert fetch({'example': ''})['success'] is True

    def test_new_pipeline_after_approval_is_held(self, fetch, approve, agent):
        fetch({'example': ''})
        approve('example')

        assert fetch({'example': '', 'new': ''})['held'] is True
        assert hold_of(agent) == {'pipelines': ['example', 'new'], 'approved': False, 'delivered': False}

    def test_stale_list_is_rejected(self, fetch, approve, agent):
        fetch({'example': '', 'new': ''})

        assert approve('example').status_code == 409
        assert hold_of(agent)['approved'] is False

    def test_nothing_to_approve(self, approve):
        assert approve('example').status_code == 409

    def test_approval_covers_one_connection(self, fetch, approve, policy):
        hold = {'pipelines': ['example'], 'approved': False, 'delivered': False}
        other = Connection.objects.create(
            name='other', connection_type='AGENT', host='other.example.com', agent_id='hold-002', policy=policy, pipeline_hold=hold,
        )
        fetch({'example': ''})
        approve('example')

        assert hold_of(other) == hold

    def test_unknown_and_centralized_connections(self, approve, test_connection):
        assert approve('example', connection_id=99999).status_code == 404
        assert approve('example', connection_id=test_connection.id).status_code == 404

    def test_get_is_rejected(self, authenticated_client):
        assert authenticated_client.get('/ConnectionManager/ApprovePipelineOverwrite/').status_code == 405

    @pytest.mark.parametrize('login', [False, True])
    def test_only_admins_can_approve(self, fetch, client, django_user_model, agent, login):
        fetch({'example': ''})
        if login:
            user = django_user_model.objects.create_user(username='readonly', password='testpass123')
            user.profile.role = 'readonly'
            user.profile.save()
            client.force_login(user)

        response = client.post('/ConnectionManager/ApprovePipelineOverwrite/', {
            'connection_id': agent.id, 'pipelines': ['example'],
        })

        assert response.status_code in (302, 401, 403)
        assert hold_of(agent)['approved'] is False

    def test_changing_the_policy_drops_the_approval(self, fetch, approve, authenticated_client, agent, policy):
        fetch({'example': ''})
        approve('example')
        policy.pk = None
        policy.name = 'Other Policy'
        policy.save()

        authenticated_client.post('/ConnectionManager/ChangeConnectionPolicy/', {
            'connection_id': agent.id, 'policy_id': policy.pk,
        })

        assert fetch({'example': ''})['held'] is True

    def test_approval_is_logged(self, fetch, approve, caplog):
        fetch({'example': ''})
        approve('example')

        assert any('testuser' in r.getMessage() and 'example' in r.getMessage() for r in caplog.records)


class TestDisplay:
    def _row(self, client, state=''):
        rows = client.get('/ConnectionManager/GetConnectionsTable/', {'state': state}).json()['connections']
        return rows[0] if rows else None

    def test_table_state_and_filter(self, fetch, approve, authenticated_client):
        assert self._row(authenticated_client, 'held') is None
        fetch({'example': ''})
        assert self._row(authenticated_client, 'held')['revision']['state'] == 'held'

        approve('example')
        assert self._row(authenticated_client, 'held') is None
        assert self._row(authenticated_client)['revision']['state'] == 'pending'

    def test_status_stream_reports_held(self, fetch, authenticated_client):
        fetch({'example': ''})

        # The stream closes every DB connection when it ends. Finish it here, with
        # that disabled, so it cannot close the connection of a later test.
        with patch('PipelineManager.manager_views.db_connections'):
            response = authenticated_client.get('/ConnectionManager/AgentStatusStream/')
            event = next(iter(response.streaming_content)).decode()
            response.close()

        assert json.loads(event[len('data: '):])[0]['revision']['state'] == 'held'

    def test_inspect_lists_pipelines_escaped(self, fetch, approve, authenticated_client, agent):
        name = '</script><b>x'
        fetch({name: ''})

        html = authenticated_client.get(f'/ConnectionManager/AgentInspect/{agent.id}/').content.decode()
        assert 'Policy sync is on hold' in html
        assert name not in html
        assert '&lt;/script&gt;&lt;b&gt;x' in html

        approve(name)
        html = authenticated_client.get(f'/ConnectionManager/AgentInspect/{agent.id}/').content.decode()
        assert 'Overwrite approved' in html
        assert 'Approve overwrite' not in html
