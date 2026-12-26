import pytest
from fastapi import HTTPException

from apps.admin.config_service import ConfigService
from apps.base.config import ensure_settings_row, initialize_system, refresh_settings
from apps.base.models import KeyValue
from core.settings import DEFAULT_CONFIG, SERVER_CONFIG, settings
from tests.conftest import TEST_ADMIN_PASSWORD


@pytest.mark.asyncio
async def test_storage_credentials_are_write_only(initialized_client):
    client = initialized_client
    login = await client.post('/admin/login', json={'password': TEST_ADMIN_PASSWORD})
    headers = {'Authorization': 'Bearer ' + login.json()['detail']['token']}
    secrets = {k: f'private-{k}' for k in ConfigService.STORAGE_SECRETS}

    async def save(patch):
        response = await client.patch('/admin/config/update', headers=headers, json=patch)
        assert response.status_code == 200
        assert all(value not in response.text for value in secrets.values())
        return response.json()['detail']

    saved = await save(secrets)
    fetched = (await client.get('/admin/config/get', headers=headers)).json()['detail']
    assert fetched == saved
    assert 'jwt_secret' not in fetched
    for key in secrets:
        assert fetched[key] == '' and fetched[f'has_{key}'] is True
    await save(fetched)
    assert secrets.items() <= (await KeyValue.get(key='settings')).value.items()
    secrets['webdav_password'] = 'replacement-value'
    await save({'webdav_password': secrets['webdav_password']})
    assert settings.webdav_password == secrets['webdav_password']
    cleared = await save({f'clear_{key}': True for key in secrets})
    for key in secrets:
        assert not cleared[f'has_{key}'] and getattr(settings, key) == ''


@pytest.mark.asyncio
@pytest.mark.parametrize('patch', [
    {'open_upload': 9}, {'chunk_expire_hours': 'invalid'}, {'upload_count': -2},
    {'login_minute': 1.1}, {'opacity': 'NaN'}, {'expire_style': []},
    {'allowed_file_types': [None]}, {'code_generate_type': 'other'},
    {'server_host': 'invalid-' + SERVER_CONFIG['server_host']},
    {'clear_webdav_password': 'false'}, {'webdav_password': 'new', 'clear_webdav_password': True},
])
async def test_reject_invalid_changes_atomically(db, patch):
    with pytest.raises(HTTPException) as error:
        await ConfigService().update_config({'name': 'not saved', **patch})
    assert error.value.status_code == 400
    assert not await KeyValue.filter(key='settings').exists()


@pytest.mark.asyncio
async def test_fresh_and_legacy_overrides(db):
    await ensure_settings_row()
    await initialize_system(TEST_ADMIN_PASSWORD, setup_options={'upload_count': 12})
    result = await ConfigService().update_config({'upload_minute': '3'})
    assert result['upload_minute'] == 3 and result['upload_count'] == 12
    assert result['upload_size'] == DEFAULT_CONFIG['upload_size']
    row = await KeyValue.get(key='settings')
    assert 'upload_size' not in row.value and 'server_port' not in row.value
    row.value = {**DEFAULT_CONFIG, **row.value, 'server_port': 0, 'custom': 'preserve'}
    await row.save()
    await refresh_settings(force=True)
    assert settings.server_port == SERVER_CONFIG['server_port']
    result = await ConfigService().update_config({'name': 'renamed'})
    assert 'custom' not in result
    assert (await KeyValue.get(key='settings')).value == {**row.value, 'name': 'renamed'}


def test_monkeypatched_override_restores_default(monkeypatch):
    original_user_config = dict(settings.user_config)
    monkeypatch.setattr(settings, 'upload_size', 1)
    assert settings.upload_size == 1
    settings.user_config = original_user_config
    monkeypatch.undo()
    assert settings.upload_size == DEFAULT_CONFIG['upload_size']
    monkeypatch.setattr(settings, 'upload_size', 2)
    monkeypatch.undo()
    assert 'upload_size' not in settings.user_config
    assert settings.upload_size == DEFAULT_CONFIG['upload_size']
