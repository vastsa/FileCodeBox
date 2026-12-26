"""Generate the admin form contract without reading the site's database."""
import json

from core.security import INTERNAL_CONFIG_KEYS
from core.settings import SystemConfig


def ts_type(schema: dict) -> str:
    if 'enum' in schema:
        return ' | '.join(json.dumps(value) for value in schema['enum'])
    if schema['type'] == 'array':
        return f"Array<{ts_type(schema['items'])}>"
    if schema['type'] == 'object':
        return f"Record<string, {ts_type(schema['additionalProperties'])}>"
    return {'string': 'string', 'integer': 'number', 'number': 'number'}[schema['type']]


if __name__ == '__main__':
    print('// From FileCodeBox: python -m scripts.export_config_types > ../FileCodeBoxNext/src/lib/config.generated.ts')
    print('export interface ConfigFields {')
    for name, field in SystemConfig.model_json_schema()['properties'].items():
        if name not in INTERNAL_CONFIG_KEYS:
            print(f'  {name}: {ts_type(field)}')
    print('}')
