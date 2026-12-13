#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Regenerate ``PipelineManager/data/ingest_processors.json`` from the Elasticsearch API specification.

Downloads ``output/schema/schema.json`` from
``elastic/elasticsearch-specification`` (about 12 MB) and keeps only the
ingest processor definitions. Commit the regenerated file.

Examples:
    uv run logstashui manage sync_ingest_processors
    uv run logstashui manage sync_ingest_processors --branch 9.3
    uv run logstashui manage sync_ingest_processors --schema /tmp/schema.json
"""

import json
import urllib.request

from django.core.management.base import BaseCommand, CommandError

from PipelineManager.ingest_processors import CATALOG_PATH, SPEC_URL, build_catalog


class Command(BaseCommand):
    """Write the ingest processor catalog used by the ingest pipeline editor."""
    help = 'Regenerate the ingest processor catalog from the Elasticsearch API specification'

    def add_arguments(self, parser):
        """Add ``--branch`` and ``--schema``."""
        parser.add_argument('--branch', default='main', help='Specification branch, e.g. main or 9.3 (default: main)')
        parser.add_argument('--schema', help='Read a local schema.json instead of downloading it')

    def handle(self, *args, **options):
        """Load the schema, build the catalog and write it next to the overlay."""
        branch = options['branch']
        try:
            if options['schema']:
                with open(options['schema'], encoding='utf-8') as handle:
                    schema = json.load(handle)
            else:
                url = SPEC_URL.format(branch=branch)
                self.stdout.write(f'Downloading {url}')
                with urllib.request.urlopen(url, timeout=120) as response:
                    schema = json.load(response)
        except (OSError, ValueError) as e:
            raise CommandError(f"Couldn't load the specification schema: {e}") from e

        catalog = build_catalog(schema, branch)
        CATALOG_PATH.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        self.stdout.write(self.style.SUCCESS(
            f"Wrote {len(catalog['processors'])} processors to {CATALOG_PATH}"
        ))
