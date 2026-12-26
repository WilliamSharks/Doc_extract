import importlib.util
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import database, llm_gateway, local_config
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette.routing import Mount


class StructureTests(unittest.TestCase):
    def setUp(self):
        self.main = load_test_app()
        self.children = (self.main.excel_app, self.main.docx_app, self.main.pdf_app)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.object(local_config, 'CONFIG_PATH', root / 'models.json'))
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(root / 'history')}))
        self.client = self.enterContext(api_client(self.main.app))
        self.enterContext(offline_network())

    def test_unused_module_is_absent_from_the_application(self):
        self.assertIsNone(importlib.util.find_spec('backend.rag_engine'))
        root = local_config.PROJECT_ROOT
        for path in (*root.glob('*.py'), *(root / 'backend').rglob('*.py')):
            self.assertFalse('rag_engine' in path.read_text(encoding='utf-8'), str(path.relative_to(root)))

    def test_only_the_unified_app_serves_the_project_frontend(self):
        from backend.unified import application
        self.assertIs(self.main.app, application.app)
        self.assertFalse(any(isinstance(route, Mount) and route.app in self.children for route in self.main.app.routes))
        page = (local_config.PROJECT_ROOT / 'demo.html').read_bytes()
        with api_client(self.main.app, authenticated=False) as public:
            for path in ('/', '/index.html'):
                response = public.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.headers['content-type'].startswith('text/html'))
                self.assertTrue(response.content == page)
        for app in self.children:
            with self.subTest(module=app.title), api_client(app) as client:
                for path in ('/', '/index.html'):
                    self.assertNotIn(path, {route.path for route in app.routes})
                    self.assertEqual(client.get(path).status_code, 404)

    def test_health_reports_only_loaded_components_and_is_public(self):
        with api_client(self.main.app, authenticated=False) as public:
            response = public.get('/health')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'status': 'healthy', 'module': 'unified', 'learning_center_loaded': True})
        for app, module in zip(self.children, ('excel', 'docx', 'pdf')):
            with api_client(app, authenticated=False) as public:
                self.assertEqual(public.get('/health').json(), {'status': 'healthy', 'module': module})

    def test_startup_requires_the_gateway_and_reports_missing_learning_center(self):
        # Use a fresh import so failure cannot change the routes of other tests.
        code = '''
            import sys
            from tests.isolated_runtime import api_client, load_test_app
            sys.modules['backend.llm_gateway'] = None
            try:
                load_test_app()
            except ImportError as exc:
                assert 'backend.llm_gateway' in str(exc)
            else:
                raise AssertionError('缺少模型网关时启动必须失败')
            del sys.modules['backend.llm_gateway']
            sys.modules['backend.learning.router'] = None
            main = load_test_app()
            with api_client(main.app, authenticated=False) as client:
                response = client.get('/health')
                assert response.status_code == 200
                assert response.json() == {'status': 'healthy', 'module': 'unified', 'learning_center_loaded': False}
        '''
        subprocess.run([sys.executable, '-c', textwrap.dedent(code)], cwd=local_config.PROJECT_ROOT, check=True)

    def test_status_and_gateway_share_aliases_defaults_and_config_precedence(self):
        from backend.unified import application
        self.assertIs(application._default_llm_values, llm_gateway.default_llm_values)
        self.assertIs(application._normalize_provider_name, llm_gateway.normalize_provider_name)
        self.assertIs(application._provider_settings, llm_gateway.provider_settings)
        self.assertFalse(self.client.get('/llm/config/status').json()['exists'])
        with patch.dict(os.environ, {
            'A23_ACTIVE_PROVIDER': ' LM Studio ', 'A23_LOCAL_PROVIDER': 'LM-Studio',
            'A23_LOCAL_MODEL': 'env-local', 'A23_LLM_PROVIDER': 'Moonshot API',
            'A23_LLM_API_KEY': secrets.token_urlsafe(), 'A23_DEEPSEEK_MODEL': 'env-cloud',
        }):
            status = self.client.get('/llm/config/status').json()['config']
            self.assertEqual(status['provider'], 'lmstudio')
            configs = status['provider_configs']
            self.assertEqual(set(configs), {'lmstudio', 'kimi', 'deepseek'})
            for alias, name, base in [('LM_Studio', 'lmstudio', 'http://127.0.0.1:1234/v1'),
                                      ('moonshot api', 'kimi', 'https://api.moonshot.cn/v1'),
                                      ('DeepSeek-API', 'deepseek', 'https://api.deepseek.com')]:
                defaults = llm_gateway.llm_config_to_kwargs({'provider': alias})
                for field in ('provider_type', 'provider', 'model', 'base_url'):
                    self.assertEqual(configs[name][field], defaults[field])
                self.assertEqual((defaults['provider'], defaults['base_url']), (name, base))
            self.assertTrue(configs['kimi']['has_api_key'])
            self.assertFalse(configs['deepseek']['has_api_key'])
            payload = {'provider': 'LM Studio', 'model': 'saved-local', 'base_url': 'http://localhost:1234/v1'}
            saved = self.client.post('/llm/config/save', json=payload).json()['config']
            self.assertEqual(saved['model'], 'saved-local')
            self.assertEqual(llm_gateway.default_llm_values('local', 'lm_studio')['base_url'], saved['base_url'])
            self.client.delete('/llm/config').raise_for_status()
            self.assertEqual(self.client.get('/llm/config/status').json()['config']['model'], 'env-local')

    def test_gemini_defaults_do_not_discover_credentials_or_allow_other_google_hosts(self):
        from backend.model_endpoint import InvalidModelURL, validate_base_url

        base = 'https://generativelanguage.googleapis.com/v1beta/openai'
        self.assertEqual(validate_base_url(base + '/', 'cloud'), base)
        for host in ('googleapis.com', 'other.googleapis.com', 'generativelanguage.googleapis.com.example.org'):
            with self.subTest(host=host), self.assertRaises(InvalidModelURL):
                validate_base_url('https://' + host + '/v1beta/openai', 'cloud')
        with self.assertRaises(InvalidModelURL):
            validate_base_url(base, 'local')

        credentials = {key: secrets.token_urlsafe() for key in (
            'DEEPSEEK_API_KEY', 'OPENAI_API_KEY', 'GOOGLE_API_KEY', 'GEMINI_API_KEY', 'A23_GEMINI_API_KEY')}
        with patch.dict(os.environ, credentials):
            defaults = llm_gateway.model_kwargs_from_engine('Gemini')
            self.assertEqual((defaults['provider'], defaults['base_url'], defaults['model']),
                             ('gemini', base, 'gemini-3.1-flash-lite'))
            self.assertFalse(defaults['api_key'])
            self.assertEqual(llm_gateway.model_kwargs_from_engine('OpenAI')['model'], 'gpt-4o-mini')
            self.assertNotIn('gemini', llm_gateway.provider_settings()[1])
            self.assertEqual(self.client.post('/llm/config/save', json={'provider': 'gemini'}).status_code, 400)

            key = secrets.token_urlsafe()
            with patch.dict(os.environ, A23_LLM_PROVIDER='Gemini', A23_LLM_API_KEY=key, A23_LLM_MODEL='custom-model'):
                active, _ = llm_gateway.provider_settings()
                self.assertEqual((active['provider'], active['base_url'], active['model']),
                                 ('gemini', base, 'custom-model'))
                self.assertTrue(secrets.compare_digest(active['api_key'], key))

    def test_english_cloud_probes_send_the_expected_chat_completion_parameters(self):
        import httpx
        from backend.model_endpoint import chat_output_limit

        for provider, model, base, limit in (
            ('openai_compatible', 'gpt-5.4-mini', 'https://api.openai.com/v1', 'max_completion_tokens'),
            ('gemini', 'gemini-3.1-flash-lite', 'https://generativelanguage.googleapis.com/v1beta/openai', 'max_tokens'),
        ):
            key = secrets.token_urlsafe()
            requests = []

            def reply(transport, request):
                requests.append(request)
                return httpx.Response(200, json={'choices': [{'message': {'content': 'OK'}}]})

            payload = {'provider_type': 'cloud', 'provider': provider, 'base_url': base, 'model': model, 'api_key': key}
            with self.subTest(provider=provider), patch.object(httpx.HTTPTransport, 'handle_request', reply):
                self.assertTrue(self.client.post('/llm/test', json=payload).json()['ok'])
                self.assertEqual(len(requests), 1)
                request = requests[0]
                self.assertEqual(str(request.url), base + '/chat/completions')
                self.assertTrue(secrets.compare_digest(request.headers['authorization'], 'Bearer ' + key))
                body = json.loads(request.content)
                self.assertEqual(body['model'], model)
                self.assertEqual({k: v for k, v in body.items() if k.endswith('_tokens')}, {limit: 32})
        local = {'base_url': 'http://localhost:8000/v1', 'model': 'gpt-5.4-mini'}
        self.assertEqual(chat_output_limit(local, 100), {'max_tokens': 100})

    def test_saved_openai_and_gemini_presets_route_independently(self):
        from backend.embedded import excel_backend

        presets = {
            'openai_compatible': ('https://api.openai.com/v1', 'gpt-5.4-mini'),
            'gemini': ('https://generativelanguage.googleapis.com/v1beta/openai', 'gemini-3.1-flash-lite'),
        }
        keys = {provider: secrets.token_urlsafe() for provider in presets}
        for provider, (base, model) in presets.items():
            payload = {'provider_type': 'cloud', 'provider': provider, 'base_url': base,
                       'model': model, 'api_key': keys[provider]}
            saved = self.client.post('/llm/config/save', json=payload).raise_for_status()
            self.assertEqual(saved.json()['config']['provider'], provider)
            self.assertFalse(any(key in saved.text for key in keys.values()))
        response = self.client.get('/llm/config/status').raise_for_status()
        self.assertFalse(any(key in response.text for key in keys.values()))
        configs = response.json()['config']['provider_configs']
        self.assertEqual(set(configs), set(presets))
        self.assertEqual(configs['gemini']['label'], 'Gemini')
        moved = llm_gateway.llm_config_to_kwargs({'provider': 'gemini', 'base_url': presets['openai_compatible'][0]})
        self.assertFalse(moved['api_key'])

        selected = []

        def record_model(task_id, path, engine, requirement, template):
            config = llm_gateway.model_kwargs_from_engine(engine)
            name = config['provider']
            same_key = secrets.compare_digest(config['api_key'], keys[name])
            selected.append((name, config['base_url'], config['model'], same_key))

        for alias, provider in [('OpenAI', 'openai_compatible'), ('openai_compatible', 'openai_compatible'),
                                ('Gemini', 'gemini')]:
            engine = llm_gateway.resolve_backend_engine(alias)
            for config in (llm_gateway.model_kwargs_from_engine(engine), llm_gateway.table_model_kwargs(alias)):
                self.assertEqual((config['provider'], config['base_url'], config['model']), (provider, *presets[provider]))
                self.assertTrue(secrets.compare_digest(config['api_key'], keys[provider]))
        with patch.object(excel_backend, 'excel_background_parse_task', record_model):
            for form in ({'provider_type': 'cloud', 'provider': 'openai_compatible'}, {'provider': 'gemini'}, {}):
                result = self.client.post('/llm/parse/batch', files={'files': ('input.txt', b'offline')}, data=form)
                result.raise_for_status()
        self.assertEqual(selected, [(name, *presets[name], True) for name in ('openai_compatible', 'gemini', 'gemini')])

    def test_legacy_custom_cloud_provider_is_used_for_status_and_parsing(self):
        from backend.embedded import excel_backend
        selected = []

        def record_model(task_id, path, engine, requirement, template):
            config = llm_gateway.model_kwargs_from_engine(engine)
            selected.append((config['provider'], config['model'], config['base_url']))

        with patch.dict(os.environ, {
            'A23_LLM_PROVIDER_TYPE': 'cloud', 'A23_LLM_PROVIDER': 'Legacy-Service',
            'A23_LLM_MODEL': 'legacy-model', 'A23_LLM_BASE_URL': 'https://api.openai.com/v1',
        }), patch.object(excel_backend, 'excel_background_parse_task', record_model):
            status = self.client.get('/llm/config/status').json()['config']
            self.assertEqual(status['available_providers'], ['legacy-service'])
            self.client.post('/llm/parse/batch', files={'files': ('input.txt', b'offline')}).raise_for_status()
        self.assertEqual(selected, [('legacy-service', 'legacy-model', 'https://api.openai.com/v1')])

    def test_table_model_names_and_environment_endpoint_overrides_use_gateway(self):
        from backend.unified import application
        with patch.dict(os.environ, {'OPENAI_BASE_URL': 'https://api.openai.com/v1',
                                    'KIMI_API_KEY': secrets.token_urlsafe(),
                                    'A23_KIMI_BASE_URL': 'https://api.moonshot.ai/v1'}):
            raw = application._ai_adjust_model_kwargs('table-model')
            self.assertEqual((raw['provider'], raw['model'], raw['base_url']),
                             ('openai_compatible', 'table-model', 'https://api.openai.com/v1'))
            legacy = application._ai_adjust_model_kwargs('moonshot-v1-8k')
            self.assertEqual((legacy['provider'], legacy['base_url']), ('kimi', 'https://api.moonshot.ai/v1'))
            self.assertFalse(bool(legacy['api_key']))
            configs = self.client.get('/llm/config/status').json()['config']['provider_configs']
            self.assertFalse(configs['kimi']['has_api_key'])

    def test_all_cancellation_routes_replay_the_write_after_failed_commit(self):
        commit = Session.commit
        for app in (self.main.app, *self.children):
            with self.subTest(app=app.title), api_client(app) as client:
                task = client.post('/upload', files={'file': ('cancel.txt', b'offline')}).json()['task_id']
                path = f'/task/{task}/cancel'
                attempts = []

                def fail_first_commit(session):
                    attempts.append(None)
                    if len(attempts) == 1:
                        raise OperationalError(None, None, sqlite3.OperationalError('database is locked'))
                    return commit(session)

                with patch.object(database, 'write_with_retry', wraps=database.write_with_retry) as retry, \
                     patch.object(Session, 'commit', fail_first_commit), patch('backend.database.time.sleep') as backoff:
                    self.assertEqual(client.post(path).json(), {'message': 'Stop request sent.', 'task_id': task, 'status': 'cancelled'})
                    retry.assert_called_once()
                    backoff.assert_called_once()
                with database.SessionLocal() as db:
                    row = db.get(database.ParseTask, task)
                    self.assertEqual(row.status, 'cancelled')
                    self.assertEqual(json.loads(row.result_json), {'cancelled': True, 'message': 'Task stopped by the user.'})
                self.assertEqual(client.post(path).json()['message'], 'Task already stopped.')
                missing = client.post('/task/missing/cancel')
                self.assertEqual(missing.status_code, 404)
                self.assertEqual(missing.json()['detail'], 'Task not found.')

    def test_cancellation_preserves_a_result_completed_before_retry(self):
        task = self.client.post('/upload', files={'file': ('finished.txt', b'offline')}).json()['task_id']
        commit = Session.commit
        finished = '{"rows": []}'

        def fail_until_completed(session):
            if not completed.called:
                raise OperationalError(None, None, sqlite3.OperationalError('database is locked'))
            return commit(session)

        def finish_task(_delay):
            with database.engine.begin() as conn:
                conn.execute(database.ParseTask.__table__.update().where(database.ParseTask.task_id == task)
                             .values(status='Completed', result_json=finished))

        with patch('backend.database.time.sleep', side_effect=finish_task) as completed, \
             patch.object(Session, 'commit', fail_until_completed):
            response = self.client.post(f'/task/{task}/cancel')
        self.assertEqual(response.json(), {'message': 'The task has finished and cannot be stopped.', 'task_id': task, 'status': 'Completed'})
        with database.SessionLocal() as db:
            self.assertEqual(db.get(database.ParseTask, task).result_json, finished)
