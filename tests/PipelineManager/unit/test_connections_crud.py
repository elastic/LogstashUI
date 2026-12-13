#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

from PipelineManager.models import Connection, Policy, Pipeline

from unittest.mock import patch, MagicMock
from django.conf import settings
import json
import pytest


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def test_policy(db):
    """Create a test policy"""
    policy = Policy.objects.create(
        name='Test Policy',
        settings_path='/etc/logstash/',
        logs_path='/var/log/logstash',
        binary_path='/usr/share/logstash/bin',
        logstash_yml='http.host: "0.0.0.0"',
        jvm_options='-Xms1g\n-Xmx1g',
        log4j2_properties='logger.logstash.name = logstash'
    )
    return policy


@pytest.fixture
def test_agent_connection(db, test_policy):
    """Create a test agent connection"""
    connection = Connection.objects.create(
        name='Test Agent',
        connection_type='AGENT',
        host='agent.example.com',
        agent_id='test-agent-001',
        is_active=True,
        policy=test_policy
    )
    return connection


@pytest.fixture
def test_pipeline(db, test_policy):
    """Create a test pipeline"""
    pipeline = Pipeline.objects.create(
        policy=test_policy,
        name='test_pipeline',
        lscl='input { beats { port => 5044 } } filter {} output { elasticsearch { hosts => ["localhost:9200"] } }',
        description='Test pipeline description'
    )
    return pipeline


# ============================================================================
# GetConnections Tests
# ============================================================================

@pytest.mark.django_db
class TestGetConnections:
    """Tests for the GetConnections view"""

    def test_returns_json_list(self, authenticated_client, test_connection):
        """Returns a JSON list of connection dicts"""
        response = authenticated_client.get('/ConnectionManager/GetConnections/')
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)
        # At least our test_connection
        ids = [c['id'] for c in data]
        assert test_connection.id in ids

    def test_returns_expected_fields(self, authenticated_client, test_connection):
        """Each connection dict has id, name, connection_type"""
        response = authenticated_client.get('/ConnectionManager/GetConnections/')
        item = response.json()[0]
        assert 'id' in item
        assert 'name' in item
        assert 'connection_type' in item

    def test_returns_all_connections(self, authenticated_client, test_connection, test_agent_connection):
        """Returns all connections regardless of type"""
        response = authenticated_client.get('/ConnectionManager/GetConnections/')
        assert response.status_code == 200
        data = response.json()
        assert len(data) >= 2
        ids = [c['id'] for c in data]
        assert test_connection.id in ids
        assert test_agent_connection.id in ids

    def test_handles_empty_connections(self, authenticated_client):
        """Returns empty list when no connections exist"""
        Connection.objects.all().delete()
        response = authenticated_client.get('/ConnectionManager/GetConnections/')
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)
        assert len(data) == 0


# ============================================================================
# AddConnection Tests
# ============================================================================

@pytest.mark.django_db
class TestAddConnection:
    """Test Connection Create operations"""

    def test_add_connection_requires_authentication(self, client):
        """Test that adding a connection requires authentication"""
        response = client.post('/ConnectionManager/AddConnection', {
            'name': 'Test',
            'connection_type': 'CENTRALIZED',
            'host': 'https://localhost:9200'
        })
        # Should redirect to login
        assert response.status_code == 302
        assert '/Management/Login/' in response.url

    @patch('PipelineManager.manager_views.check_connectivity')
    def test_add_connection_success(self, mock_test_connectivity, authenticated_client):
        """Test successful connection creation"""
        # Mock successful connectivity test
        mock_test_connectivity.return_value = (True, "Connection successful", [], [])

        response = authenticated_client.post('/ConnectionManager/AddConnection', {
            'name': 'Test Connection',
            'connection_type': 'CENTRALIZED',
            'connection_mode': 'url',
            'host': 'https://localhost:9200',
            'username': 'elastic',
            'password': 'changeme'
        })

        assert response.status_code == 200
        response_data = json.loads(response.content)
        assert response_data['success'] is True
        assert 'Connection created and tested successfully!' in response_data['message']
        assert 'connection_id' in response_data

        # Verify connection was created
        assert Connection.objects.filter(name='Test Connection').exists()

    @patch('PipelineManager.manager_views.check_connectivity')
    def test_add_connection_failed_connectivity(self, mock_test_connectivity, authenticated_client):
        """Test connection creation with failed connectivity test"""
        # Mock failed connectivity test
        mock_test_connectivity.return_value = (False, "Connection failed: Timeout", [], [])

        response = authenticated_client.post('/ConnectionManager/AddConnection', {
            'name': 'Bad Connection',
            'connection_type': 'CENTRALIZED',
            'connection_mode': 'url',
            'host': 'https://invalid:9200',
            'username': 'elastic',
            'password': 'wrong'
        })

        assert response.status_code == 200
        response_data = json.loads(response.content)
        assert response_data['success'] is False
        assert 'Connection failed: Timeout' in response_data['error']

        # Verify connection was NOT created (deleted after failed test)
        assert not Connection.objects.filter(name='Bad Connection').exists()

    @patch('PipelineManager.manager_views.check_connectivity')
    def test_add_connection_host_rows_and_warnings(self, mock_check, authenticated_client):
        """Modal rows are saved in order and failed-node warnings are returned."""
        warning = 'Elasticsearch node https://es2.lab:9200 is unreachable: refused'
        mock_check.return_value = (True, '{}', [warning], ['https://es1.lab:9243'])

        response = authenticated_client.post('/ConnectionManager/AddConnection', {
            'name': 'Rows', 'connection_type': 'CENTRALIZED', 'connection_mode': 'url',
            'auth_type': 'basic', 'username': 'elastic', 'password': 'x',
            'es_host_url': ['https://es1.lab:9243', 'https://es2.lab'],
            'es_host_port': ['', '9200'],
            'kibana_url': 'https://kb.lab:5601',
        })

        data = response.json()
        assert data['success'] is True
        assert data['warnings'] == [warning]
        assert data['reachable'] == ['https://es1.lab:9243']
        conn = Connection.objects.get(name='Rows')

        detail = authenticated_client.get(f'/ConnectionManager/GetConnection/{conn.id}/').json()['connection']
        assert detail['es_hosts'] == ['https://es1.lab:9243', 'https://es2.lab:9200']
        assert detail['kibana_url'] == 'https://kb.lab:5601'

        rows = authenticated_client.get('/ConnectionManager/GetConnectionsTable/').json()['connections']
        row = next(r for r in rows if r['pk'] == conn.id)
        assert row['es_hosts'] == ['https://es1.lab:9243', 'https://es2.lab:9200']

    def test_add_connection_invalid_form(self, authenticated_client):
        """Test connection creation with invalid form data"""
        response = authenticated_client.post('/ConnectionManager/AddConnection', {
            'name': '',  # Empty name should fail validation
            'connection_type': 'CENTRALIZED'
        })

        assert response.status_code == 200
        response_data = json.loads(response.content)
        assert response_data['success'] is False
        assert 'error' in response_data
        # Check that the error contains form validation messages
        assert 'name' in response_data['error'] or 'This field is required' in response_data['error']

    def test_add_connection_form_errors_are_plain_text(self, authenticated_client):
        """The modal shows errors in toasts, so they must not be HTML."""
        response = authenticated_client.post('/ConnectionManager/AddConnection', {
            'name': '', 'connection_type': 'CENTRALIZED', 'connection_mode': 'url',
            'auth_type': 'basic', 'es_host_url': [''], 'es_host_port': [''],
        })
        error = response.json()['error']
        assert '<' not in error
        assert 'This field is required.' in error

    @patch('PipelineManager.manager_views.check_connectivity')
    def test_add_connection_all_nodes_down_returns_node_errors(self, mock_check, authenticated_client):
        node_errors = ['Elasticsearch node https://es1.lab:9200 is unreachable: refused',
                       'Elasticsearch node https://es2.lab:9200 is unreachable: refused']
        mock_check.return_value = (False, 'both down', node_errors, [])
        response = authenticated_client.post('/ConnectionManager/AddConnection', {
            'name': 'Down', 'connection_type': 'CENTRALIZED', 'connection_mode': 'url',
            'auth_type': 'basic', 'username': 'elastic', 'password': 'x',
            'es_host_url': ['https://es1.lab', 'https://es2.lab'], 'es_host_port': ['9200', '9200'],
        })
        data = response.json()
        assert data['success'] is False
        assert data['node_errors'] == node_errors
        assert not Connection.objects.filter(name='Down').exists()

    def test_add_connection_get_returns_405(self, authenticated_client):
        """AddConnection only accepts POST — GET returns 405"""
        response = authenticated_client.get('/ConnectionManager/AddConnection')
        assert response.status_code == 405


# ============================================================================
# DeleteConnection Tests
# ============================================================================

@pytest.mark.django_db
class TestDeleteConnection:
    """Test Connection Delete operations"""

    def test_delete_connection(self, authenticated_client, test_connection):
        """Test connection deletion"""
        connection_id = test_connection.id

        response = authenticated_client.post(f'/ConnectionManager/DeleteConnection/{connection_id}/')

        assert response.status_code == 200
        # acceptance A10: view returns JsonResponse({'success': True}) (connections_crud.py:350)
        assert response.json() == {'success': True}

        # Verify connection was deleted
        assert not Connection.objects.filter(id=connection_id).exists()

    def test_delete_nonexistent_connection(self, authenticated_client):
        """Test deleting a connection that doesn't exist"""
        response = authenticated_client.post('/ConnectionManager/DeleteConnection/99999/')

        assert response.status_code == 404
        assert b'Connection not found' in response.content

    def test_delete_connection_missing_id(self, authenticated_client):
        """Test deleting without connection_id"""
        response = authenticated_client.post('/ConnectionManager/DeleteConnection/')

        assert response.status_code in [400, 404]  # Either bad request or not found

    def test_delete_connection_get_returns_405(self, authenticated_client, test_connection):
        """DeleteConnection only accepts POST — GET returns 405"""
        response = authenticated_client.get(
            f'/ConnectionManager/DeleteConnection/{test_connection.id}/'
        )
        assert response.status_code == 405


# ============================================================================
# UpgradeAgent Tests
# ============================================================================

@pytest.mark.django_db
class TestUpgradeAgent:
    """Tests for the UpgradeAgent endpoint"""

    def test_upgrade_agent_success(self, authenticated_client, test_agent_connection):
        """Test successful agent upgrade request"""
        response = authenticated_client.post(
            f'/ConnectionManager/UpgradeAgent/{test_agent_connection.id}/'
        )

        assert response.status_code == 200
        data = response.json()
        assert data['success'] is True
        assert 'upgrade' in data['message'].lower()

        # Verify desired_agent_version was set
        test_agent_connection.refresh_from_db()
        assert test_agent_connection.desired_agent_version == settings.__PREFERRED_LS_AGENT_VERSION__

    def test_upgrade_agent_missing_id(self, authenticated_client):
        """Test upgrade without connection_id"""
        response = authenticated_client.post('/ConnectionManager/UpgradeAgent/')

        assert response.status_code in [400, 404]
        if response.status_code == 400:
            data = response.json()
            assert data['success'] is False
            assert 'Connection ID is required' in data['error']

    def test_upgrade_agent_nonexistent(self, authenticated_client):
        """Test upgrade for non-existent connection"""
        response = authenticated_client.post('/ConnectionManager/UpgradeAgent/99999/')

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False
        assert 'Connection not found' in data['error']

    def test_upgrade_agent_centralized_connection(self, authenticated_client, test_connection):
        """Test that centralized connections cannot be upgraded"""
        response = authenticated_client.post(
            f'/ConnectionManager/UpgradeAgent/{test_connection.id}/'
        )

        assert response.status_code == 400
        data = response.json()
        assert data['success'] is False
        assert 'Only agent connections can be upgraded' in data['error']

    def test_upgrade_agent_wrong_method(self, authenticated_client, test_agent_connection):
        """Test that GET requests are rejected"""
        response = authenticated_client.get(
            f'/ConnectionManager/UpgradeAgent/{test_agent_connection.id}/'
        )

        assert response.status_code == 405
        data = response.json()
        assert data['success'] is False
        assert 'Method not allowed' in data['error']


# ============================================================================
# ChangeConnectionPolicy Tests
# ============================================================================

@pytest.mark.django_db
class TestChangeConnectionPolicy:
    """Tests for the change_connection_policy endpoint"""

    def test_change_policy_success(self, authenticated_client, test_agent_connection, test_policy):
        """Test successful policy change"""
        # Create a new policy
        new_policy = Policy.objects.create(
            name='New Policy',
            settings_path='/etc/logstash/',
            logs_path='/var/log/logstash',
            binary_path='/usr/share/logstash/bin',
            logstash_yml='http.host: "127.0.0.1"',
            jvm_options='-Xms2g\n-Xmx2g',
            log4j2_properties='logger.logstash.name = logstash'
        )

        response = authenticated_client.post('/ConnectionManager/ChangeConnectionPolicy/', {
            'connection_id': test_agent_connection.id,
            'policy_id': new_policy.id
        })

        assert response.status_code == 200
        data = response.json()
        assert data['success'] is True

        # Verify policy was changed
        test_agent_connection.refresh_from_db()
        assert test_agent_connection.policy == new_policy

    def test_change_policy_missing_connection_id(self, authenticated_client, test_policy):
        """Test policy change without connection_id"""
        response = authenticated_client.post('/ConnectionManager/ChangeConnectionPolicy/', {
            'policy_id': test_policy.id
        })

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False
        assert 'connection not found' in data['error'].lower()

    def test_change_policy_missing_policy_id(self, authenticated_client, test_agent_connection):
        """Test policy change without policy_id"""
        response = authenticated_client.post('/ConnectionManager/ChangeConnectionPolicy/', {
            'connection_id': test_agent_connection.id
        })

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False
        assert 'Policy not found' in data['error']

    def test_change_policy_nonexistent_connection(self, authenticated_client, test_policy):
        """Test policy change for non-existent connection"""
        response = authenticated_client.post('/ConnectionManager/ChangeConnectionPolicy/', {
            'connection_id': 99999,
            'policy_id': test_policy.id
        })

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False
        assert 'connection not found' in data['error'].lower()

    def test_change_policy_nonexistent_policy(self, authenticated_client, test_agent_connection):
        """Test policy change to non-existent policy"""
        response = authenticated_client.post('/ConnectionManager/ChangeConnectionPolicy/', {
            'connection_id': test_agent_connection.id,
            'policy_id': 99999
        })

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False
        assert 'Policy not found' in data['error']

    def test_change_policy_centralized_connection(self, authenticated_client, test_connection, test_policy):
        """Test that centralized connections cannot have policy changed"""
        response = authenticated_client.post('/ConnectionManager/ChangeConnectionPolicy/', {
            'connection_id': test_connection.id,
            'policy_id': test_policy.id
        })

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False

    def test_change_policy_wrong_method(self, authenticated_client, test_agent_connection, test_policy):
        """Test that GET requests are rejected"""
        response = authenticated_client.get('/ConnectionManager/ChangeConnectionPolicy/')

        assert response.status_code == 405
        data = response.json()
        assert data['success'] is False
        assert 'Method not allowed' in data['error']


# ============================================================================
# RestartLogstash Tests
# ============================================================================

@pytest.mark.django_db
class TestRestartLogstash:
    """Tests for the restart_logstash endpoint"""

    def test_restart_logstash_success(self, authenticated_client, test_agent_connection):
        """Test successful restart request"""
        response = authenticated_client.post('/ConnectionManager/RestartLogstash/', {
            'connection_id': test_agent_connection.id
        })

        assert response.status_code == 200
        data = response.json()
        assert data['success'] is True

        # Verify restart flag was set
        test_agent_connection.refresh_from_db()
        assert test_agent_connection.restart_on_next_checkin is True

    def test_restart_logstash_missing_connection_id(self, authenticated_client):
        """Test restart without connection_id"""
        response = authenticated_client.post('/ConnectionManager/RestartLogstash/', {})

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False
        assert 'connection not found' in data['error'].lower()

    def test_restart_logstash_nonexistent_connection(self, authenticated_client):
        """Test restart for non-existent connection"""
        response = authenticated_client.post('/ConnectionManager/RestartLogstash/', {
            'connection_id': 99999
        })

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False
        assert 'connection not found' in data['error'].lower()

    def test_restart_logstash_centralized_connection(self, authenticated_client, test_connection):
        """Test that centralized connections cannot be restarted"""
        response = authenticated_client.post('/ConnectionManager/RestartLogstash/', {
            'connection_id': test_connection.id
        })

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False

    def test_restart_logstash_wrong_method(self, authenticated_client):
        """Test that GET requests are rejected"""
        response = authenticated_client.get('/ConnectionManager/RestartLogstash/')

        assert response.status_code == 405
        data = response.json()
        assert data['success'] is False
        assert 'Method not allowed' in data['error']


# ============================================================================
# GetPipelines Tests
# ============================================================================

@pytest.mark.django_db
class TestGetPipelines:
    """Tests for the GetPipelines endpoint"""

    @patch('PipelineManager.connections_crud.get_elastic_connection')
    def test_get_pipelines_centralized_success(self, mock_get_es, authenticated_client, test_connection):
        """Test getting pipelines for centralized connection"""
        # Mock Elasticsearch connection
        mock_es = MagicMock()
        mock_es.logstash.get_pipeline.return_value = {
            'test_pipeline': {
                'description': 'Test pipeline',
                'last_modified': '2025-01-14T12:00:00.000Z'
            }
        }
        mock_get_es.return_value = mock_es

        response = authenticated_client.get(f'/ConnectionManager/GetPipelines/{test_connection.id}/')

        assert response.status_code == 200
        assert b'test_pipeline' in response.content

    def test_get_pipelines_agent_success(self, authenticated_client, test_agent_connection, test_pipeline):
        """Test getting pipelines for agent connection"""
        response = authenticated_client.get(f'/ConnectionManager/GetPipelines/{test_agent_connection.id}/')

        assert response.status_code == 200
        assert b'test_pipeline' in response.content
        assert b'Test pipeline description' in response.content

    def test_get_pipelines_agent_no_policy(self, authenticated_client):
        """Test getting pipelines for agent without policy"""
        agent = Connection.objects.create(
            name='No Policy Agent',
            connection_type='AGENT',
            host='nopolicy.example.com',
            agent_id='nopolicy-001',
            is_active=True,
            policy=None
        )

        response = authenticated_client.get(f'/ConnectionManager/GetPipelines/{agent.id}/')

        assert response.status_code == 200
        # Should return empty pipelines list

    def test_get_pipelines_nonexistent_connection(self, authenticated_client):
        """Test getting pipelines for non-existent connection"""
        response = authenticated_client.get('/ConnectionManager/GetPipelines/99999/')

        assert response.status_code == 404
        assert b'Connection not found' in response.content

    @patch('PipelineManager.connections_crud.get_elastic_connection')
    def test_get_pipelines_centralized_connection_error(self, mock_get_es, authenticated_client, test_connection):
        """Test handling of Elasticsearch connection errors"""
        # Mock connection error
        mock_get_es.side_effect = Exception("Connection failed")

        response = authenticated_client.get(f'/ConnectionManager/GetPipelines/{test_connection.id}/')

        # Should still return 200 but with empty pipelines
        assert response.status_code == 200

    @patch('PipelineManager.connections_crud.get_elastic_connection')
    def test_centralized_row_has_cpm_and_ingest_tabs(self, mock_get_es, authenticated_client, test_connection):
        """Elasticsearch rows render both tabs; agent rows do not."""
        mock_get_es.return_value.logstash.get_pipeline.return_value = {}

        response = authenticated_client.get(f'/ConnectionManager/GetPipelines/{test_connection.id}/')

        assert b'Logstash CPM' in response.content
        assert b'Elastic Ingest Pipelines' in response.content
        assert f'/ConnectionManager/GetIngestPipelines/{test_connection.id}/'.encode() in response.content

    def test_agent_row_has_no_tabs(self, authenticated_client, test_agent_connection):
        response = authenticated_client.get(f'/ConnectionManager/GetPipelines/{test_agent_connection.id}/')

        assert b'Elastic Ingest Pipelines' not in response.content


@pytest.mark.django_db
class TestGetIngestPipelines:
    """Tests for the GetIngestPipelines endpoint"""

    @patch('PipelineManager.connections_crud.get_elastic_connection')
    def test_renders_cards_and_call_tree(self, mock_get_es, authenticated_client, test_connection):
        mock_get_es.return_value.ingest.get_pipeline.return_value = {
            'logs-cisco_duo.auth-2.15.1': {
                'description': 'Pipeline for parsing cisco_duo authentication logs',
                'processors': [{'pipeline': {'name': 'global@custom', 'ignore_missing_pipeline': True}}],
                '_meta': {'managed': True, 'package': {'name': 'cisco_duo'}},
            },
            'zeta-pipeline': {'processors': [{'set': {}}]},
        }

        response = authenticated_client.get(f'/ConnectionManager/GetIngestPipelines/{test_connection.id}/')

        assert response.status_code == 200
        content = response.content.decode()
        assert '2 pipelines in 2 groups' in content
        assert content.index('cisco_duo') < content.index('User-created')
        assert '2.15.1' in content
        # Trees load per card on demand.
        assert 'global@custom' not in content
        assert 'GetIngestPipelineCard' in content

    @patch('PipelineManager.connections_crud.get_elastic_connection')
    def test_empty_cluster(self, mock_get_es, authenticated_client, test_connection):
        mock_get_es.return_value.ingest.get_pipeline.return_value = {}

        response = authenticated_client.get(f'/ConnectionManager/GetIngestPipelines/{test_connection.id}/')

        assert response.status_code == 200
        assert b'No ingest pipelines' in response.content

    @patch('PipelineManager.connections_crud.get_elastic_connection')
    def test_elasticsearch_error_is_shown(self, mock_get_es, authenticated_client, test_connection):
        mock_get_es.side_effect = Exception("Connection failed")

        response = authenticated_client.get(f'/ConnectionManager/GetIngestPipelines/{test_connection.id}/')

        assert response.status_code == 200
        assert b'Connection failed' in response.content

    def test_agent_connection_not_found(self, authenticated_client, test_agent_connection):
        response = authenticated_client.get(f'/ConnectionManager/GetIngestPipelines/{test_agent_connection.id}/')

        assert response.status_code == 404


INGEST_SAMPLE = {
    'logs-cisco_duo.auth-2.15.1': {
        'description': 'Pipeline for parsing cisco_duo authentication logs',
        'processors': [
            {'pipeline': {'name': 'logs-cisco_duo.auth@custom', 'ignore_missing_pipeline': True}},
            {'pipeline': {'name': 'logs-cisco_duo.auth-2.15.1-geo'}},
        ],
        '_meta': {'managed': True, 'package': {'name': 'cisco_duo'}},
    },
    'logs-cisco_duo.auth-2.15.1-geo': {'processors': [{'set': {}}], '_meta': {'managed': True}},
    'zeta-pipeline': {'processors': [{'set': {}}, {'set': {}}]},
}


@pytest.fixture
def ingest_es():
    from django.core.cache import cache
    cache.clear()
    with patch('PipelineManager.connections_crud.get_elastic_connection') as mock_get_es:
        mock_get_es.return_value.ingest.get_pipeline.return_value = INGEST_SAMPLE
        yield mock_get_es
    cache.clear()


@pytest.fixture
def readonly_client(db):
    from django.contrib.auth.models import User
    from django.test import Client
    from Management.models import UserProfile
    user = User.objects.create_user(username='ro', password='ropass123')
    UserProfile.objects.update_or_create(user=user, defaults={'role': 'readonly'})
    client = Client()
    client.login(username='ro', password='ropass123')
    return client


@pytest.mark.django_db
class TestIngestPipelineDetailAndList:
    """Lazy card details and list mode share one cached fetch."""

    def test_card_detail_renders_tree(self, ingest_es, authenticated_client, test_connection):
        response = authenticated_client.get(
            f'/ConnectionManager/GetIngestPipelineCard/{test_connection.id}/', {'card': 'cisco_duo'}
        )

        content = response.content.decode()
        assert response.status_code == 200
        assert '…-geo' in content
        assert '1 hook' in content
        assert 'logs-cisco_duo.auth@custom' in content

    def test_unknown_card(self, ingest_es, authenticated_client, test_connection):
        response = authenticated_client.get(
            f'/ConnectionManager/GetIngestPipelineCard/{test_connection.id}/', {'card': 'nope'}
        )

        assert b'no longer exists' in response.content

    def test_list_ships_rows_as_json(self, ingest_es, authenticated_client, test_connection):
        response = authenticated_client.get(f'/ConnectionManager/GetIngestPipelineList/{test_connection.id}/')

        content = response.content.decode()
        assert response.status_code == 200
        assert f'id="ingestRows-{test_connection.id}"' in content
        assert 'zeta-pipeline' in content
        assert 'IngestPipelines/Editor/' in content

    def test_cache_avoids_second_fetch(self, ingest_es, authenticated_client, test_connection):
        authenticated_client.get(f'/ConnectionManager/GetIngestPipelines/{test_connection.id}/')
        authenticated_client.get(f'/ConnectionManager/GetIngestPipelineCard/{test_connection.id}/', {'card': 'cisco_duo'})
        authenticated_client.get(f'/ConnectionManager/GetIngestPipelineList/{test_connection.id}/')

        assert ingest_es.return_value.ingest.get_pipeline.call_count == 1


@pytest.mark.django_db
class TestIngestPipelineActionViews:
    """Duplicate, rename and delete are admin-only JSON POSTs that clear the cache."""

    @patch('PipelineManager.connections_crud.duplicate_ingest_pipeline', return_value='app (duplicate)')
    def test_duplicate(self, mock_duplicate, ingest_es, authenticated_client, test_connection):
        from django.core.cache import cache
        cache.set(f'ingest_pipelines:{test_connection.id}', {'stale': True})

        response = authenticated_client.post(
            f'/ConnectionManager/DuplicateIngestPipeline/{test_connection.id}/', {'pipeline': 'app'}
        )

        assert response.json() == {'success': True, 'message': "Duplicated as 'app (duplicate)'"}
        mock_duplicate.assert_called_once_with(test_connection.id, 'app')
        assert cache.get(f'ingest_pipelines:{test_connection.id}') is None

    @patch('PipelineManager.connections_crud.rename_ingest_pipeline')
    def test_rename_refusal_is_400(self, mock_rename, ingest_es, authenticated_client, test_connection):
        from Common.elastic_utils import IngestPipelineError
        mock_rename.side_effect = IngestPipelineError("An ingest pipeline named 'b' already exists")

        response = authenticated_client.post(
            f'/ConnectionManager/RenameIngestPipeline/{test_connection.id}/', {'pipeline': 'a', 'new_name': 'b'}
        )

        assert response.status_code == 400
        assert 'already exists' in response.json()['error']

    @patch('PipelineManager.connections_crud.delete_ingest_pipeline')
    def test_delete(self, mock_delete, ingest_es, authenticated_client, test_connection):
        response = authenticated_client.post(
            f'/ConnectionManager/DeleteIngestPipeline/{test_connection.id}/', {'pipeline': 'app'}
        )

        assert response.json()['success'] is True
        mock_delete.assert_called_once_with(test_connection.id, 'app')

    def test_get_not_allowed(self, authenticated_client, test_connection):
        response = authenticated_client.get(f'/ConnectionManager/DeleteIngestPipeline/{test_connection.id}/')

        assert response.status_code == 405

    @patch('PipelineManager.connections_crud.delete_ingest_pipeline')
    def test_readonly_denied(self, mock_delete, readonly_client, test_connection):
        response = readonly_client.post(
            f'/ConnectionManager/DeleteIngestPipeline/{test_connection.id}/', {'pipeline': 'app'}
        )

        assert response.status_code == 403
        mock_delete.assert_not_called()


@pytest.mark.django_db
class TestIngestPipelineEditor:
    URL = '/ConnectionManager/IngestPipelines/Editor/'

    @patch('Common.elastic_utils.get_ingest_pipeline')
    def test_renders_pipeline_json(self, mock_get, authenticated_client, test_connection):
        mock_get.return_value = {'description': 'App logs', 'processors': [{'set': {'field': 'a', 'value': 1}}]}

        response = authenticated_client.get(self.URL, {'es_id': test_connection.id, 'pipeline': 'logs-app'})

        content = response.content.decode()
        assert response.status_code == 200
        assert 'logs-app' in content
        assert 'Test Connection' in content
        assert 'id="ingest-pipeline-json"' in content
        assert 'App logs' in content
        assert 'id="graphModeBtn"' in content
        mock_get.assert_called_once_with(test_connection.id, 'logs-app')

    @patch('Common.elastic_utils.get_ingest_pipeline', return_value=None)
    def test_missing_pipeline(self, mock_get, authenticated_client, test_connection):
        response = authenticated_client.get(self.URL, {'es_id': test_connection.id, 'pipeline': 'gone'})

        assert response.status_code == 200
        assert b"doesn&#x27;t exist" in response.content
        assert b'ingestPipelineTextEditor' not in response.content

    @patch('Common.elastic_utils.get_ingest_pipeline', side_effect=Exception('Connection failed'))
    def test_elasticsearch_error(self, mock_get, authenticated_client, test_connection):
        response = authenticated_client.get(self.URL, {'es_id': test_connection.id, 'pipeline': 'logs-app'})

        assert response.status_code == 200
        assert b'Connection failed' in response.content

    def test_requires_centralized_connection(self, authenticated_client, test_agent_connection):
        response = authenticated_client.get(
            '/ConnectionManager/IngestPipelines/Editor/', {'es_id': test_agent_connection.id, 'pipeline': 'x'}
        )

        assert response.status_code == 400

    @patch('Common.elastic_utils.get_ingest_pipeline', return_value={'processors': []})
    def test_embeds_processor_catalog(self, mock_get, authenticated_client, test_connection):
        response = authenticated_client.get(self.URL, {'es_id': test_connection.id, 'pipeline': 'logs-app'})

        assert b'id="ingest-processor-catalog"' in response.content
        assert b'Managed by Elastic' not in response.content

    @patch('Common.elastic_utils.get_ingest_pipeline', return_value={'processors': [], '_meta': {'managed': True}})
    def test_warns_on_managed_pipeline(self, mock_get, authenticated_client, test_connection):
        response = authenticated_client.get(self.URL, {'es_id': test_connection.id, 'pipeline': 'logs-app'})

        assert b'Managed by Elastic' in response.content

    @patch('Common.elastic_utils.get_ingest_pipeline')
    def test_managed_pipeline_suggests_most_specific_custom(self, mock_get, authenticated_client, test_connection):
        managed = {'_meta': {'managed': True}, 'processors': [
            {'pipeline': {'name': 'global@custom', 'ignore_missing_pipeline': True}},
            {'pipeline': {'name': 'logs-app.audit@custom', 'ignore_missing_pipeline': True}},
        ]}
        mock_get.side_effect = lambda connection_id, name: managed if name == 'logs-app.audit-1.0.0' else None

        response = authenticated_client.get(self.URL, {'es_id': test_connection.id, 'pipeline': 'logs-app.audit-1.0.0'})

        content = response.content.decode()
        assert f'pipeline=logs-app.audit%40custom' in content
        assert '(not created yet)' in content

    @patch('Common.elastic_utils.get_ingest_pipeline', return_value=None)
    def test_missing_custom_pipeline_opens_empty(self, mock_get, authenticated_client, test_connection):
        response = authenticated_client.get(self.URL, {'es_id': test_connection.id, 'pipeline': 'logs-app@custom'})

        content = response.content.decode()
        assert 'ingestPipelineTextEditor' in content
        assert 'Add processors and save to create it' in content
        assert '\\"processors\\": []' in content


@pytest.mark.django_db
class TestSaveIngestPipeline:
    URL = '/ConnectionManager/SaveIngestPipeline/'

    def post(self, client, body):
        return client.post(self.URL, json.dumps(body), content_type='application/json')

    @patch('Common.elastic_utils.create_ingest_pipeline')
    def test_saves_without_system_timestamps(self, mock_create, authenticated_client, test_connection):
        pipeline = {'processors': [{'set': {'field': 'a', 'value': 1}}], 'modified_date_millis': 1}

        response = self.post(authenticated_client, {'es_id': test_connection.id, 'name': 'logs-app', 'pipeline': pipeline})

        assert response.status_code == 200
        assert response.json()['success'] is True
        mock_create.assert_called_once_with(test_connection.id, 'logs-app', {'processors': [{'set': {'field': 'a', 'value': 1}}]})

    @patch('Common.elastic_utils.create_ingest_pipeline')
    def test_reports_elasticsearch_reason(self, mock_create, authenticated_client, test_connection):
        error = Exception('BadRequestError(400)')
        error.body = {'error': {'root_cause': [{'reason': '[field] required property is missing'}]}}
        mock_create.side_effect = error

        response = self.post(authenticated_client, {'es_id': test_connection.id, 'name': 'x', 'pipeline': {'processors': []}})

        assert response.status_code == 400
        assert response.json()['error'] == '[field] required property is missing'

    def test_rejects_missing_name_and_bad_pipeline(self, authenticated_client, test_connection):
        assert self.post(authenticated_client, {'es_id': test_connection.id, 'pipeline': {}}).status_code == 400
        assert self.post(authenticated_client, {'es_id': test_connection.id, 'name': 'x', 'pipeline': []}).status_code == 400

    def test_rejects_agent_connection(self, authenticated_client, test_agent_connection):
        response = self.post(authenticated_client, {'es_id': test_agent_connection.id, 'name': 'x', 'pipeline': {}})

        assert response.status_code == 404

    @patch('Common.elastic_utils.create_ingest_pipeline')
    def test_readonly_denied(self, mock_create, readonly_client, test_connection):
        response = self.post(readonly_client, {'es_id': test_connection.id, 'name': 'x', 'pipeline': {}})

        assert response.status_code == 403
        mock_create.assert_not_called()


@pytest.mark.django_db
class TestSimulateIngestPipeline:
    URL = '/ConnectionManager/SimulateIngestPipeline/'

    @patch('Common.elastic_utils.simulate_ingest_pipeline_verbose')
    def test_returns_verbose_result(self, mock_simulate, authenticated_client, test_connection):
        mock_simulate.return_value = {'docs': [{'processor_results': [{'status': 'success'}]}]}
        docs = [{'_source': {'message': 'HI'}}]

        response = authenticated_client.post(self.URL, json.dumps(
            {'es_id': test_connection.id, 'pipeline': {'processors': [], 'created_date': 'x'}, 'docs': docs}
        ), content_type='application/json')

        assert response.status_code == 200
        assert response.json()['result']['docs'][0]['processor_results'][0]['status'] == 'success'
        mock_simulate.assert_called_once_with(test_connection.id, {'processors': []}, docs)

    def test_requires_documents(self, authenticated_client, test_connection):
        response = authenticated_client.post(self.URL, json.dumps(
            {'es_id': test_connection.id, 'pipeline': {'processors': []}, 'docs': []}
        ), content_type='application/json')

        assert response.status_code == 400


# ============================================================================
# GetPolicyPipelines Tests
# ============================================================================

@pytest.mark.django_db
class TestGetPolicyPipelines:
    """Tests for the GetPolicyPipelines endpoint"""

    def test_get_policy_pipelines_success(self, authenticated_client, test_policy, test_pipeline):
        """Test getting pipelines for a policy"""
        response = authenticated_client.get(
            f'/ConnectionManager/GetPolicyPipelines/?policy_id={test_policy.id}'
        )

        assert response.status_code == 200
        data = response.json()
        assert data['success'] is True
        assert len(data['pipelines']) == 1
        assert data['pipelines'][0]['name'] == 'test_pipeline'
        assert data['pipelines'][0]['description'] == 'Test pipeline description'

    def test_get_policy_pipelines_empty(self, authenticated_client, test_policy):
        """Test getting pipelines when policy has none"""
        response = authenticated_client.get(
            f'/ConnectionManager/GetPolicyPipelines/?policy_id={test_policy.id}'
        )

        assert response.status_code == 200
        data = response.json()
        assert data['success'] is True
        assert len(data['pipelines']) == 0

    def test_get_policy_pipelines_missing_policy_id(self, authenticated_client):
        """Test getting pipelines without policy_id"""
        response = authenticated_client.get('/ConnectionManager/GetPolicyPipelines/')

        assert response.status_code == 400
        data = response.json()
        assert data['success'] is False
        assert 'Policy ID is required' in data['error']

    def test_get_policy_pipelines_nonexistent_policy(self, authenticated_client):
        """Test getting pipelines for non-existent policy"""
        response = authenticated_client.get('/ConnectionManager/GetPolicyPipelines/?policy_id=99999')

        assert response.status_code == 404
        data = response.json()
        assert data['success'] is False
        assert 'not found' in data['error']

    def test_get_policy_pipelines_multiple(self, authenticated_client, test_policy):
        """Test getting multiple pipelines for a policy"""
        # Create multiple pipelines
        Pipeline.objects.create(
            policy=test_policy,
            name='pipeline1',
            lscl='input {} filter {} output {}',
            description='Pipeline 1'
        )
        Pipeline.objects.create(
            policy=test_policy,
            name='pipeline2',
            lscl='input {} filter {} output {}',
            description='Pipeline 2'
        )

        response = authenticated_client.get(
            f'/ConnectionManager/GetPolicyPipelines/?policy_id={test_policy.id}'
        )

        assert response.status_code == 200
        data = response.json()
        assert data['success'] is True
        assert len(data['pipelines']) == 2
        names = [p['name'] for p in data['pipelines']]
        assert 'pipeline1' in names
        assert 'pipeline2' in names
