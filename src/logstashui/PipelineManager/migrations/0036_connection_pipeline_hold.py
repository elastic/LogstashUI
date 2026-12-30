#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

from django.db import migrations, models


class Migration(migrations.Migration):
    """Add pipeline_hold to Connection.

    Records host pipelines the agent did not create, which hold the policy
    sync until an admin approves overwriting them.
    """

    dependencies = [
        ('PipelineManager', '0035_connection_es_hosts_backfill'),
    ]

    operations = [
        migrations.AddField(
            model_name='connection',
            name='pipeline_hold',
            field=models.JSONField(
                blank=True,
                help_text='Host pipelines the agent did not create, and whether an admin approved overwriting them',
                null=True,
            ),
        ),
    ]
