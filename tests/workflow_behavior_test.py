"""Execute workflow scripts with real shells and isolated consumer repositories."""
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

import yaml

from pins import MISE_RELEASE, V_SEMVER_TAG, assert_nonempty_pin

ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())


def workflow_files():
    directory = ROOT / '.github/workflows'
    return sorted(set(directory.glob('*.yml')) | set(directory.glob('*.yaml')))


def step(name, identity):
    return next(s for job in workflow(name)['jobs'].values() for s in job.get('steps', []) if s.get('id', s.get('name')) == identity)


def python_heredocs(script):
    """Extract literal Python heredocs, including quoted and tab-stripped forms."""
    pattern = r'\bpython(?:3(?:\.\d+)?)?\b[^\n]*?<<(?P<tabs>-?)[ \t]*(?P<quote>[\'\"]?)(?P<delimiter>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)[^\n]*\n'
    for match in re.finditer(pattern, script):
        delimiter = re.escape(match['delimiter'])
        end = re.search(r'^' + (r'\t*' if match['tabs'] else '') + delimiter + r'\r?$', script[match.end():], re.M)
        if end is None:
            raise ValueError('Unterminated Python heredoc: ' + match['delimiter'])
        body = script[match.end():match.end() + end.start()]
        yield '\n'.join(line.lstrip('\t') for line in body.splitlines()) if match['tabs'] else body


def expression(value, event='push', ref='refs/heads/main', source='owner/project', steps_context=None, run_id=1, run_attempt=1, head_ref='release-please--main', author='github-actions[bot]', job_success=True, sha='a' * 40, head_sha='b' * 40, **inputs):
    """Evaluate the simple boolean/string GitHub expressions used by these guards."""
    github = SimpleNamespace(repository='owner/project', event_name=event, ref=ref, run_id=run_id, run_attempt=run_attempt, head_ref=head_ref, sha=sha,
        event=SimpleNamespace(repository=SimpleNamespace(default_branch='main'),
            pull_request=SimpleNamespace(head=SimpleNamespace(repo=SimpleNamespace(full_name=source), sha=head_sha), user=SimpleNamespace(login=author))))
    def evaluate(match):
        code = match.group(1).replace('&&', 'and').replace('||', 'or')
        code = re.sub(r'!(?!=)', 'not ', code)
        code = re.sub(r'\binputs\.([A-Za-z0-9_-]+)', lambda item: "inputs[" + repr(item.group(1)) + "]", code)
        code = re.sub(r'\bsteps\.([A-Za-z0-9_-]+)', lambda item: 'steps.' + item.group(1).replace('-', '_'), code)
        code = re.sub(r'\.outputs\.([A-Za-z0-9_-]+)', lambda item: '.outputs.' + item.group(1).replace('-', '_'), code)
        steps = steps_context or SimpleNamespace(cache_metadata=SimpleNamespace(outputs=SimpleNamespace(paths='/cache/dependencies', build_cache='/cache/build')))
        return str(eval(code, {'__builtins__': {}}, {'github': github, 'inputs': inputs, 'steps': steps, 'true': True, 'false': False, 'success': lambda: job_success, 'failure': lambda: not job_success, 'always': lambda: True, 'hashFiles': lambda *patterns: '|'.join(patterns), 'format': lambda text, *args: text.format(*args), 'startsWith': lambda text, prefix: text.startswith(prefix)}))
    return re.sub(r'\$\{\{\s*(.*?)\s*\}\}', evaluate, value)


class Scripts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'nested project'
        self.project.mkdir()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'], GITHUB_WORKSPACE=str(self.root), RUNNER_TEMP=str(self.root), RUNNER_OS='Linux', RUNNER_ARCH='X64', GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/main', GITHUB_REF_NAME='main', GITHUB_REPOSITORY='owner/project', GITHUB_OUTPUT=str(self.root / 'outputs'), GITHUB_STEP_SUMMARY=str(self.root / 'summary'), GITHUB_PATH=str(self.root / 'path'))

    def stub(self, name, source):
        path = self.bin / name
        path.write_text('#!/usr/bin/env python3\n' + source)
        path.chmod(0o755)

    def run_step(self, name, identity, **env):
        return subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', step(name, identity)['run']], cwd=self.project, env={**self.env, 'COVERAGE_NAME': 'test-coverage', 'RETENTION': '7', **env}, text=True, capture_output=True, timeout=45)

    def okay(self, result):
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_all_embedded_python_compiles_and_shells_parse(self):
        for path in workflow_files():
            for job in yaml.safe_load(path.read_text())['jobs'].values():
                for script in job.get('steps', []):
                    if 'run' not in script:
                        continue
                    with self.subTest(workflow=path.name, step=script.get('name')):
                        parsed = subprocess.run(['bash', '-n'], input=script['run'], text=True, capture_output=True)
                        self.okay(parsed)
                        for block in python_heredocs(script['run']):
                            compile(block, path.name, 'exec')

    def test_python_syntax_coverage_includes_alternate_heredoc_forms(self):
        for opening, closing, prefix in [('<<PY', 'PY', ''), ("<<'PY'", 'PY', ''), ('<<"CODE"', 'CODE', ''), ("<<'EOF'", 'EOF', ''), ('<<-END', '\tEND', '\t')]:
            with self.subTest(opening=opening):
                body = prefix + 'value = 42\n' + prefix + 'assert value == 42\n'
                script = 'python3 -I - ' + opening + '\n' + body + closing + '\n'
                blocks = list(python_heredocs(script))
                self.assertEqual(1, len(blocks))
                compile(blocks[0], '<fixture>', 'exec')
                broken = script.replace('value = 42', 'value = (')
                with self.assertRaises(SyntaxError):
                    compile(next(python_heredocs(broken)), '<fixture>', 'exec')
        self.assertEqual([], list(python_heredocs("cat <<'PY'\nnot Python\nPY\n")))

    def task_env(self, **changes):
        defaults = dict(DEFAULT_TASK='ci', TASK_PREFIX='', TASK_ENV='', TASK_JOBS='4', PHASE_INSTALL='false', PHASE_LINT='false', PHASE_BUILD='false', PHASE_TEST='false', PHASE_VET='false', PHASE_FMT='false')
        return dict(defaults, **changes)

    def test_tasks_use_one_process_and_separators_without_shell_evaluation(self):
        self.stub('mise', 'import json, sys\nprint(json.dumps(sys.argv[1:]))\n')
        result = self.run_step('ci.yml', 'tasks', **self.task_env(PHASE_INSTALL='true', PHASE_TEST='true', TASK_ENV='VALUE=a "quoted" $(touch injected)\n'))
        self.okay(result)
        args = json.loads(result.stdout)
        self.assertEqual(['run', '--skip-tools', '--jobs', '4', 'install', ':::', 'test'], args)
        self.assertFalse((self.project / 'injected').exists())
        for change in [dict(TASK_ENV='PATH=bad'), dict(DEFAULT_TASK=''), dict(DEFAULT_TASK='ci;echo injected'), dict(TASK_JOBS='0'), dict(TASK_ENV='bad line')]:
            with self.subTest(change=change):
                self.assertNotEqual(0, self.run_step('ci.yml', 'tasks', **self.task_env(**change)).returncode)

    def test_real_mise_graph_installs_shared_dependency_once(self):
        mise = shutil.which('mise')
        if not mise:
            self.fail('mise must be installed to verify task graph behavior')
        (self.bin / 'mise').symlink_to(mise)
        (self.project / 'mise.toml').write_text('''[tasks.install]
run = "sleep 0.1; echo install >> count"
[tasks.build]
depends = ["install"]
run = "test -f count"
[tasks.test]
depends = ["install"]
run = "test -f count"
''')
        result = self.run_step('ci.yml', 'tasks', **self.task_env(PHASE_INSTALL='true', PHASE_BUILD='true', PHASE_TEST='true'), MISE_TRUSTED_CONFIG_PATHS=str(self.root), MISE_YES='1')
        self.okay(result)
        self.assertEqual('install\n', (self.project / 'count').read_text())
        self.assertNotEqual(0, self.run_step('ci.yml', 'tasks', **self.task_env(DEFAULT_TASK='missing'), MISE_TRUSTED_CONFIG_PATHS=str(self.root)).returncode)

    def test_artifact_paths_apply_directory_to_every_line_and_reject_escape(self):
        self.okay(self.run_step('ci.yml', 'paths', BUILD_PATHS='dist\ncoverage/out\n!dist/private\n', FAILURE_PATHS='logs'))
        output = Path(self.env['GITHUB_OUTPUT']).read_text()
        for suffix in ['dist', 'coverage/out', 'dist/private', 'logs']:
            self.assertIn(str(self.project / suffix), output)
        # Relative paths may select a sibling project, but never leave the repo.
        self.okay(self.run_step('ci.yml', 'paths', BUILD_PATHS='../shared/dist', FAILURE_PATHS=''))
        self.assertIn(str(self.root / 'shared/dist'), Path(self.env['GITHUB_OUTPUT']).read_text())
        self.assertNotEqual(0, self.run_step('ci.yml', 'paths', BUILD_PATHS='../../outside', FAILURE_PATHS='').returncode)

    def test_artifact_retention_respects_the_actual_repository_cap(self):
        for retention, limit, okay in [('7', '14', True), ('15', '14', False), ('100', '90', False), ('100', '400', True), ('0', '90', False), ('-1', '90', False), ('1.5', '90', False)]:
            result = self.run_step('ci.yml', 'Validate CI inputs', ARTIFACT_PATH='', ARTIFACT_NAME='', RETENTION=retention, GITHUB_RETENTION_DAYS=limit)
            self.assertEqual(okay, result.returncode == 0, result.stdout + result.stderr)
            for name in ['go-ci.yml', 'aube-ci.yml']:
                result = self.run_step(name, 'paths', COVERAGE_PATHS='', FAILURE_PATHS='', RETENTION=retention, GITHUB_RETENTION_DAYS=limit)
                self.assertEqual(okay, result.returncode == 0, result.stdout + result.stderr)

    def test_cache_saves_follow_required_artifact_uploads(self):
        for name in ['ci.yml', 'go-ci.yml']:
            for job in workflow(name)['jobs'].values():
                steps = job.get('steps', [])
                uploads = [i for i, item in enumerate(steps) if item.get('uses', '').startswith('actions/upload-artifact@')]
                saves = [i for i, item in enumerate(steps) if item.get('uses', '').startswith('actions/cache/save@')]
                if uploads and saves:
                    self.assertLess(max(uploads), min(saves))

    def test_configured_artifact_paths_require_an_inclusion(self):
        for name, identity, variable in [('ci.yml', 'paths', 'BUILD_PATHS'), ('go-ci.yml', 'paths', 'COVERAGE_PATHS'), ('aube-ci.yml', 'paths', 'COVERAGE_PATHS')]:
            for paths in ['   ', '\n\t\n', '!coverage/private']:
                env = {'BUILD_PATHS': '', 'COVERAGE_PATHS': '', 'FAILURE_PATHS': '', variable: paths}
                result = self.run_step(name, identity, **env)
                self.assertNotEqual(0, result.returncode, (name, paths))
                self.assertIn('at least one inclusion', result.stderr)

    def test_go_empty_directory_resolves_to_repository_module(self):
        for name in ['go-ci.yml', 'go-lint.yml', 'go-security.yml', 'go-goreleaser.yml']:
            setup = step(name, 'Set up Go')['with']['go-version-file']
            self.assertEqual('./go.mod', expression(setup, **{'go-version-file': '', 'working-directory': ''}))
            self.assertEqual('nested/go.mod', expression(setup, **{'go-version-file': '', 'working-directory': 'nested'}))
            self.assertEqual('tools/go.mod', expression(setup, **{'go-version-file': 'tools/go.mod', 'working-directory': ''}))

    def test_artifact_names_fail_before_build_for_backend_forbidden_characters(self):
        for name in ['packages/server', 'back\\slash', 'a:b', 'a"b', 'a<b', 'a>b', 'a|b', 'a*b', 'a?b', 'a\rb', 'a\nb', 'coverage server-α']:
            valid = name == 'coverage server-α'
            cases = [('ci.yml', 'Validate CI inputs', dict(ARTIFACT_PATH='dist', ARTIFACT_NAME=name, RETENTION='7'))]
            cases += [(workflow_name, 'paths', dict(COVERAGE_PATHS='coverage.out', COVERAGE_NAME=name, FAILURE_PATHS='')) for workflow_name in ['go-ci.yml', 'aube-ci.yml']]
            cases += [('ci.yml', 'Validate CI inputs', dict(ARTIFACT_PATH='', ARTIFACT_NAME='', FAILURE_NAME=name, RETENTION='7')), ('go-ci.yml', 'paths', dict(COVERAGE_PATHS='', FAILURE_PATHS='logs', FAILURE_NAME=name))]
            for workflow_name, identity, env in cases:
                with self.subTest(workflow=workflow_name, name=name, env=env):
                    result = self.run_step(workflow_name, identity, **env)
                    self.assertEqual(valid, result.returncode == 0, result.stdout + result.stderr)

    def test_adapter_artifact_paths_apply_nested_directory_to_every_line(self):
        guard = step('go-ci.yml', 'Validate coverage inputs')['if']
        for path, name, run, rejected in [('coverage.out', '', True, True), ('', 'report', True, True), ('coverage.out', 'report', False, True), ('coverage.out', 'report', True, False), ('', '', False, False)]:
            self.assertEqual(str(rejected), expression(guard, **{'coverage-path': path, 'coverage-artifact-name': name, 'run-test': run}))
        for name in ['go-ci.yml', 'aube-ci.yml']:
            Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
            self.okay(self.run_step(name, 'paths', COVERAGE_PATHS='coverage.out\nreports/*.xml\n!reports/private', FAILURE_PATHS='logs\nerrors'))
            output = Path(self.env['GITHUB_OUTPUT']).read_text()
            for path in ['coverage.out', 'reports/*.xml', 'reports/private', 'logs', 'errors']:
                self.assertIn(str(self.project / path), output)
            self.assertNotEqual(0, self.run_step(name, 'paths', COVERAGE_PATHS='../../outside', FAILURE_PATHS='').returncode)
        self.project = self.root
        for name, variables in [('go-ci.yml', dict(COVERAGE_PATHS='.', FAILURE_PATHS='')), ('aube-ci.yml', dict(COVERAGE_PATHS='.', FAILURE_PATHS='')), ('ci.yml', dict(BUILD_PATHS='.', FAILURE_PATHS=''))]:
            self.assertNotEqual(0, self.run_step(name, 'paths', **variables).returncode)

    def test_cache_detection_skips_tools_installed_later_by_consumer_tasks(self):
        (self.bin / 'bash').symlink_to('/bin/bash')
        (self.bin / 'python3').symlink_to(sys.executable)
        for lockfile in ['pnpm-lock.yaml', 'package-lock.json', 'yarn.lock', 'bun.lock', 'go.mod']:
            with self.subTest(lockfile=lockfile):
                path = self.project / lockfile
                path.touch()
                Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
                result = self.run_step('ci.yml', 'cache-metadata', PATH=str(self.bin), EXTRA_PATHS='', PLAYWRIGHT_CACHE='false')
                self.okay(result)
                self.assertIn('Skipping automatic', result.stdout)
                self.assertIn('build_cache=\n', Path(self.env['GITHUB_OUTPUT']).read_text())
                path.unlink()
        # A present but uninitialized Corepack shim must not block the tasks either.
        (self.project / 'pnpm-lock.yaml').touch()
        self.stub('pnpm', 'import sys\nsys.exit(1)\n')
        self.okay(self.run_step('ci.yml', 'cache-metadata', PATH=str(self.bin), EXTRA_PATHS='.cache/custom', PLAYWRIGHT_CACHE='false'))
        self.assertIn(str(self.project / '.cache/custom'), Path(self.env['GITHUB_OUTPUT']).read_text())

    def test_empty_project_directory_normalizes_workflows_and_cache_patterns(self):
        for name in ['ci.yml', 'aube-ci.yml', 'nvim-format.yml', 'nvim-lint.yml', 'nvim-tests.yml']:
            for job in workflow(name)['jobs'].values():
                directory = job.get('defaults', {}).get('run', {}).get('working-directory')
                if directory:
                    self.assertEqual('.', expression(directory, **{'working-directory': ''}), name)
                    self.assertEqual('nested', expression(directory, **{'working-directory': 'nested'}), name)
        self.assertEqual('.', expression(step('ci.yml', 'Install mise')['with']['working_directory'], **{'working-directory': ''}))
        for name in ['dependencies', 'go-build-cache']:
            config = step('ci.yml', name)['with']
            for field in ['key', 'restore-keys']:
                for call in re.findall(r'\$\{\{\s*hashFiles\(.*?\)\s*\}\}', config.get(field, ''), re.S):
                    empty = expression(call, **{'working-directory': '', 'cache-dependency-path': ''})
                    root = expression(call, **{'working-directory': '.', 'cache-dependency-path': ''})
                    self.assertEqual(root, empty, call)

    def test_yarn_cache_metadata_registers_classic_and_modern_stores(self):
        (self.project / 'yarn.lock').write_text('')
        for modern in [True, False]:
            self.stub('yarn', "import sys\na=sys.argv[1:]\nprint('4.0.0' if a == ['--version'] else " + repr('/tmp/modern-yarn' if modern else 'undefined') + " if a == ['config', 'get', 'cacheFolder'] else '/tmp/classic-yarn')\n")
            Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
            self.okay(self.run_step('ci.yml', 'cache-metadata', EXTRA_PATHS='', PLAYWRIGHT_CACHE='false'))
            self.assertIn('/tmp/modern-yarn' if modern else '/tmp/classic-yarn', Path(self.env['GITHUB_OUTPUT']).read_text())

    def test_cache_metadata_uses_project_and_runtime_and_browser_opt_in(self):
        (self.project / 'package-lock.json').write_text('{}')
        self.stub('npm', "print('/tmp/npm-store')\n")
        self.stub('node', "print('v24.0.0')\n")
        self.okay(self.run_step('ci.yml', 'cache-metadata', EXTRA_PATHS='', PLAYWRIGHT_CACHE='false'))
        output = Path(self.env['GITHUB_OUTPUT']).read_text()
        self.assertIn('/tmp/npm-store', output)
        self.assertNotIn('ms-playwright', output)
        first_scope = re.search(r'scope=(.*)', output).group(1)
        self.project = self.root / 'another project'
        self.project.mkdir()
        self.okay(self.run_step('ci.yml', 'cache-metadata', EXTRA_PATHS='', PLAYWRIGHT_CACHE='true'))
        output = Path(self.env['GITHUB_OUTPUT']).read_text()
        self.assertIn('ms-playwright', output)
        self.assertNotEqual(first_scope, re.findall(r'scope=(.*)', output)[-1])

    def test_cargo_cache_selects_downloads_without_a_lockfile_or_cargo_binary(self):
        (self.project / 'Cargo.toml').write_text('[workspace]\nmembers = []\n')
        (self.bin / 'bash').symlink_to('/bin/bash')
        (self.bin / 'python3').symlink_to(sys.executable)
        home = self.root / 'home'
        home.mkdir()
        self.okay(self.run_step('ci.yml', 'cache-metadata', PATH=str(self.bin), HOME=str(home),
            CARGO_HOME='', EXTRA_PATHS='', PLAYWRIGHT_CACHE='false'))
        output = Path(self.env['GITHUB_OUTPUT']).read_text()
        paths = output.partition('paths<<CACHE_PATHS\n')[2].partition('\nCACHE_PATHS\n')[0].splitlines()
        self.assertCountEqual([str(home / '.cargo/registry/index'), str(home / '.cargo/registry/cache'),
            str(home / '.cargo/git/db')], paths)
        self.assertIn('build_cache=\n', output)

    def test_cargo_cache_respects_configured_home_in_mixed_projects(self):
        (self.project / 'Cargo.toml').write_text('[workspace]\nmembers = []\n')
        (self.project / 'package-lock.json').write_text('{}')
        self.stub('npm', "print('/tmp/npm-store')\n")
        self.stub('node', "print('v24.0.0')\n")
        output_path = Path(self.env['GITHUB_OUTPUT'])
        for configured, home in [('cargo data', self.project.resolve() / 'cargo data'),
            (str(self.root / 'shared cargo'), self.root / 'shared cargo')]:
            with self.subTest(cargo_home=configured):
                output_path.unlink(missing_ok=True)
                self.okay(self.run_step('ci.yml', 'cache-metadata', CARGO_HOME=configured,
                    EXTRA_PATHS='', PLAYWRIGHT_CACHE='false'))
                paths = output_path.read_text().partition('paths<<CACHE_PATHS\n')[2].partition('\nCACHE_PATHS\n')[0].splitlines()
                self.assertCountEqual(['/tmp/npm-store', str(home / 'registry/index'),
                    str(home / 'registry/cache'), str(home / 'git/db')], paths)

    def test_cargo_cache_key_covers_lockless_workspace_members(self):
        root_manifest = self.project / 'Cargo.toml'
        member_manifest = self.project / 'crates/member/Cargo.toml'
        member_manifest.parent.mkdir(parents=True)
        for manifest in [root_manifest, member_manifest]:
            manifest.touch()
        key = step('ci.yml', 'dependencies')['with']['key']
        hash_files = re.search(r'\$\{\{\s*hashFiles\(.*?\)\s*\}\}', key, re.S).group()
        patterns = expression(hash_files, **{'working-directory': self.project.name, 'cache-dependency-path': ''})
        matched = {path for pattern in patterns.split('|') if pattern for path in self.root.glob(pattern)}
        self.assertEqual({root_manifest, member_manifest}, matched)

    def test_extra_cache_paths_resolve_from_the_consumer_project(self):
        self.okay(self.run_step('ci.yml', 'cache-metadata', EXTRA_PATHS='.cache/compiler\n~/.cache/global\n/tmp/absolute-cache\n!.cache/private', PLAYWRIGHT_CACHE='false'))
        output = Path(self.env['GITHUB_OUTPUT']).read_text()
        self.assertIn(str(self.project / '.cache/compiler'), output)
        self.assertIn(str(Path.home() / '.cache/global'), output)
        self.assertIn('/tmp/absolute-cache', output)
        self.assertIn('!' + str(self.project.resolve() / '.cache/private'), output)

    def test_dependency_cache_keys_change_with_the_actual_path_set(self):
        digests = []
        for paths, browsers in [('compiler', 'false'), ('compiler\nother', 'false'), ('compiler', 'true'), ('compiler', 'false'), ('other\ncompiler', 'false')]:
            Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
            self.okay(self.run_step('ci.yml', 'cache-metadata', EXTRA_PATHS=paths, PLAYWRIGHT_CACHE=browsers))
            digests.append(re.search(r'path_set=(.*)', Path(self.env['GITHUB_OUTPUT']).read_text()).group(1))
        self.assertEqual(digests[0], digests[3])
        self.assertEqual(digests[1], digests[4])
        self.assertEqual(3, len(set(digests)))
        cache = step('ci.yml', 'dependencies')['with']
        for key in ['key', 'restore-keys']:
            self.assertIn('steps.cache-metadata.outputs.path_set', cache[key])

    def test_advisory_lint_failures_cannot_write_any_lint_cache(self):
        job = workflow('go-lint.yml')['jobs']['lint']
        for outcome in ['success', 'failure']:
            outputs = SimpleNamespace(cache_hit='false')
            context = SimpleNamespace(lint=SimpleNamespace(outcome=outcome), go_module_cache=SimpleNamespace(outputs=outputs), go_build_cache=SimpleNamespace(outputs=outputs), lint_cache=SimpleNamespace(outputs=outputs))
            expressions = [item['if'] for item in job['steps'] if item.get('uses', '').startswith('actions/cache/save@')]
            for guard in expressions:
                self.assertEqual(str(outcome == 'success'), expression(guard, steps_context=context, cache=True, **{'save-cache': True}))
                self.assertEqual('False', expression(guard, event='pull_request', steps_context=context, cache=True, **{'save-cache': True}))
        lint = step('go-lint.yml', 'lint')
        self.assertTrue(lint['with']['skip-save-cache'])
        self.assertTrue(lint['with']['skip-cache'])
        self.assertEqual(lint['env']['GOLANGCI_LINT_CACHE'], step('go-lint.yml', 'lint-cache')['with']['path'])

    def test_all_explicit_cache_writers_require_opt_in_and_default_branch_authority(self):
        outputs = SimpleNamespace(cache_hit='false', cache_primary_key='fixture', cacheable='true')
        context = SimpleNamespace(**{name: SimpleNamespace(outputs=outputs) for name in ['dependencies', 'go_build_cache', 'go_module_cache', 'scanner_cache', 'scanner', 'lint_cache']}, lint=SimpleNamespace(outcome='success'))
        for name in ['ci.yml', 'go-ci.yml', 'go-lint.yml', 'go-security.yml', 'go-goreleaser.yml']:
            for job in workflow(name)['jobs'].values():
                for item in job.get('steps', []):
                    if item.get('uses', '').startswith('actions/setup-go@'):
                        self.assertFalse(item['with']['cache'])
                    if not item.get('uses', '').startswith('actions/cache/save@'):
                        continue
                    for event, ref, enabled, save, allowed in [('push', 'refs/heads/main', True, True, True), ('workflow_dispatch', 'refs/heads/main', True, True, True), ('workflow_dispatch', 'refs/heads/feature', True, True, False), ('push', 'refs/heads/feature', True, True, False), ('pull_request', 'refs/heads/main', True, True, False), ('pull_request_target', 'refs/heads/main', True, True, False), ('push', 'refs/heads/main', False, True, False), ('push', 'refs/heads/main', True, False, False)]:
                        with self.subTest(workflow=name, step=item['name'], event=event, ref=ref, enabled=enabled, save=save):
                            self.assertEqual(str(allowed), expression(item['if'], event=event, ref=ref, steps_context=context, cache=enabled, **{'save-cache': save}))
                            self.assertEqual('False', expression(item['if'], event=event, ref=ref, steps_context=context, job_success=False, cache=enabled, **{'save-cache': save}))

    def test_dependency_cache_fallback_cannot_match_a_build_cache(self):
        dependencies = step('ci.yml', 'dependencies')['with']
        build = step('ci.yml', 'go-build-cache')['with']
        normalize = lambda text: re.sub(r'\s+', '', text)
        self.assertFalse(normalize(build['key']).startswith(normalize(dependencies['restore-keys'])))

    def test_installed_tool_paths_expose_selected_runtime_without_shims(self):
        selected = self.root / 'selected runtime' / 'bin'
        selected.mkdir(parents=True)
        (selected / 'node').write_text('#!/bin/sh\necho v24.0.0\n')
        (selected / 'node').chmod(0o755)
        self.stub('mise', 'print(' + repr(str(selected) + '\n' + str(self.root / 'missing')) + ')\n')
        self.stub('node', "print('v22.0.0')\n")
        for name in ['ci.yml', 'contract-tests.yml']:
            self.okay(self.run_step(name, 'Expose installed tool binaries'))
        paths = Path(self.env['GITHUB_PATH']).read_text().splitlines()
        self.assertEqual([str(selected), str(selected)], paths)
        selected_env = dict(self.env, PATH=paths[0] + os.pathsep + self.env['PATH'])
        result = subprocess.run(['node', '--version'], env=selected_env, text=True, capture_output=True)
        self.okay(result)
        self.assertEqual('v24.0.0', result.stdout.strip())

    def test_documented_callers_match_required_inputs_secrets_and_permissions(self):
        examples = (ROOT / 'docs/examples.md').read_text()
        documented = set()
        for block in re.findall(r'```yaml\n(.*?)\n```', examples, re.S):
            caller = yaml.safe_load(block)
            for job in caller.get('jobs', {}).values():
                use = job.get('uses', '')
                if not use.startswith('matt-riley/matt-riley-ci/.github/workflows/'):
                    continue
                name = use.split('/')[-1].split('@')[0]
                documented.add(name)
                target = workflow(name)
                contract = target.get('on', target.get(True))['workflow_call']
                for kind, supplied in [('inputs', job.get('with', {})), ('secrets', job.get('secrets', {}))]:
                    for key, spec in contract.get(kind, {}).items():
                        if spec.get('required'):
                            self.assertIn(key, supplied, name + ': missing ' + key)
                    self.assertFalse(set(supplied) - set(contract.get(kind, {})), name + ': unknown ' + kind)
                permissions = job.get('permissions', caller.get('permissions', {}))
                rank = {'none': 0, 'read': 1, 'write': 2}
                for callee in target['jobs'].values():
                    for key, level in callee.get('permissions', target.get('permissions', {})).items():
                        self.assertGreaterEqual(rank[permissions.get(key, 'none')], rank[level], name + ': ' + key)
        expected = {p.name for p in workflow_files() if p.name != 'contract-tests.yml' and isinstance(workflow(p.name).get('on', workflow(p.name).get(True)), dict) and 'workflow_call' in workflow(p.name).get('on', workflow(p.name).get(True))}
        self.assertEqual(expected, documented)

    def test_luacheck_checks_asset_bytes_before_exposing_or_executing(self):
        import hashlib
        payload = b'fixed asset'
        digest = hashlib.sha256(payload).hexdigest()
        self.stub('gh', "import pathlib, sys\na=sys.argv\npathlib.Path(a[a.index('--dir')+1], 'luacheck').write_bytes(b'fixed asset')\n")
        args = dict(VERSION=workflow('nvim-lint.yml')['on']['workflow_call']['inputs']['luacheck-version']['default'], EXPECTED_SHA256='0' * 64)
        result = self.run_step('nvim-lint.yml', 'Install luacheck', **args)
        self.assertNotEqual(0, result.returncode)
        self.assertIn('checksum mismatch', result.stderr)
        asset = self.root / 'luacheck-bin' / 'luacheck'
        self.assertFalse(asset.stat().st_mode & 0o111)
        self.assertFalse(Path(self.env['GITHUB_PATH']).exists())
        self.okay(self.run_step('nvim-lint.yml', 'Install luacheck', **dict(args, EXPECTED_SHA256=digest)))
        self.assertTrue(asset.stat().st_mode & 0o111)
        self.assertIn(str(asset.parent), Path(self.env['GITHUB_PATH']).read_text())
        Path(self.env['GITHUB_PATH']).unlink()
        self.assertNotEqual(0, self.run_step('nvim-lint.yml', 'Install luacheck', **dict(args, EXPECTED_SHA256='invalid')).returncode)
        self.assertFalse(Path(self.env['GITHUB_PATH']).exists())

    def test_pinned_and_explicit_archives_verify_before_extracting(self):
        import hashlib
        digest = hashlib.sha256(b'fixture asset').hexdigest()
        self.stub('gh', '''import json, os, pathlib, sys
a = sys.argv
if a[1:3] == ['release', 'view'] or (a[1] == 'api' and a[2].endswith('/tags/nightly')):
    print(json.dumps({'assets': [{'id':123, 'name':os.environ.get('METADATA_NAME', 'nvim-linux-x86_64.tar.gz'), 'digest':'sha256:''' + digest + ''''}]}))
elif a[1] == 'api': sys.stdout.buffer.write(b'fixture asset')
else: pathlib.Path(a[a.index('--dir')+1], a[a.index('--pattern')+1]).write_bytes(b'fixture asset')
''')
        for command in ['tar', 'unzip']:
            self.stub(command, "import os, pathlib\np=pathlib.Path(os.environ['RUNNER_TEMP']); (p/'extracted').touch(); (p/'stylua-bin').mkdir(exist_ok=True); (p/'stylua-bin/stylua').touch()\n")
        for name, identity, input_key in [('nvim-tests.yml', 'Install Neovim', 'neovim-version'), ('nvim-format.yml', 'Install stylua', 'stylua-version')]:
            pinned = workflow(name)['on']['workflow_call']['inputs'][input_key]['default']
            assert_nonempty_pin(self, pinned, V_SEMVER_TAG, input_key)
            with self.subTest(workflow=name):
                for version, expected in [(pinned, ''), ('v9.9.9', ''), ('v9.9.9', '0' * 64)]:
                    (self.root / 'extracted').unlink(missing_ok=True)
                    Path(self.env['GITHUB_PATH']).unlink(missing_ok=True)
                    result = self.run_step(name, identity, VERSION=version, EXPECTED_SHA256=expected)
                    self.assertNotEqual(0, result.returncode)
                    self.assertFalse((self.root / 'extracted').exists())
                    self.assertFalse(Path(self.env['GITHUB_PATH']).exists())
                for version in ['v9.9.9', pinned]:
                    self.okay(self.run_step(name, identity, VERSION=version, EXPECTED_SHA256=digest))
                    self.assertTrue((self.root / 'extracted').exists())
                    (self.root / 'extracted').unlink()
        self.okay(self.run_step('nvim-tests.yml', 'Install Neovim', VERSION='nightly', EXPECTED_SHA256=''))
        (self.root / 'extracted').unlink()
        Path(self.env['GITHUB_PATH']).unlink()
        result = self.run_step('nvim-tests.yml', 'Install Neovim', VERSION='nightly', EXPECTED_SHA256='', METADATA_NAME='unrelated-asset.tar.gz')
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((self.root / 'extracted').exists())
        self.assertFalse(Path(self.env['GITHUB_PATH']).exists())

    def test_neovim_nightly_download_uses_snapshot_asset_id_and_bounded_retry(self):
        import hashlib
        old_digest = hashlib.sha256(b'old nightly').hexdigest()
        new_digest = hashlib.sha256(b'new nightly').hexdigest()
        self.stub('gh', '''import json, os, pathlib, sys
a = sys.argv[1:]
root = pathlib.Path(os.environ['RUNNER_TEMP'])
with (root / 'nightly-calls').open('a') as out: out.write(' '.join(a) + '\\n')
if a[:2] == ['release', 'download']:
    pathlib.Path(a[a.index('--dir')+1], a[a.index('--pattern')+1]).write_bytes(b'old nightly')
elif a[:2] == ['release', 'view']:
    print(json.dumps({'assets':[{'name':'nvim-linux-x86_64.tar.gz','id':2,'digest':'sha256:''' + new_digest + ''''}]}))
elif a[0] == 'api' and a[1].endswith('/tags/nightly'):
    count = root / 'metadata-count'
    index = int(count.read_text()) + 1 if count.exists() else 1
    count.write_text(str(index))
    print(json.dumps({'assets':[{'name':'nvim-linux-x86_64.tar.gz','id':index,'digest':'sha256:' + (''' + repr(old_digest) + ''' if index == 1 else ''' + repr(new_digest) + ''')}]}))
elif a[0] == 'api' and '/assets/' in a[1]:
    index = int(a[1].split('/')[-1])
    if os.environ.get('FAIL_FIRST') == 'true' and index == 1: sys.exit(1)
    sys.stdout.buffer.write(b'corrupt' if os.environ.get('CORRUPT') == 'true' else b'old nightly' if index == 1 else b'new nightly')
else: sys.exit('unexpected request')
''')
        self.stub('tar', "import os, pathlib\npathlib.Path(os.environ['RUNNER_TEMP'], 'extracted').touch()\n")
        for fail_first, corrupt, succeeds, requests in [('false', 'false', True, 1), ('true', 'false', True, 2), ('false', 'true', False, 2)]:
            for path in ['metadata-count', 'nightly-calls', 'extracted', 'path']:
                (self.root / path).unlink(missing_ok=True)
            result = self.run_step('nvim-tests.yml', 'Install Neovim', VERSION='nightly', EXPECTED_SHA256='', FAIL_FIRST=fail_first, CORRUPT=corrupt)
            self.assertEqual(succeeds, result.returncode == 0, result.stdout + result.stderr)
            calls = (self.root / 'nightly-calls').read_text().splitlines()
            self.assertTrue(calls[0].startswith('api repos/neovim/neovim/releases/tags/nightly'), calls)
            self.assertEqual(requests, sum('/tags/nightly' in c for c in calls))
            self.assertFalse(any('release download' in c for c in calls))
            self.assertEqual(succeeds, (self.root / 'extracted').exists())
            self.assertEqual(succeeds, Path(self.env['GITHUB_PATH']).exists())

    def test_validation_runner_jobs_have_read_only_permissions(self):
        suite = workflow('contract-tests.yml')
        for name, job in suite['jobs'].items():
            if 'runs-on' in job:
                self.assertNotIn('write', job.get('permissions', suite['permissions']).values(), name)
        active = {
            'ci.yml': 'ci', 'go-ci.yml': 'test', 'go-lint.yml': 'lint',
            'go-security.yml': 'govulncheck', 'aube-ci.yml': 'ci',
            'nvim-format.yml': 'stylua', 'nvim-lint.yml': 'luacheck',
            'nvim-tests.yml': 'tests', 'docker-ghcr-publish.yml': 'build',
            'go-goreleaser.yml': 'snapshot',
        }
        for name, job_id in active.items():
            self.assertNotIn('write', workflow(name)['jobs'][job_id]['permissions'].values(), name)
        release = workflow('go-goreleaser.yml')['jobs']
        self.assertEqual('${{ inputs.snapshot }}', release['snapshot']['if'])
        self.assertNotIn('environment', release['snapshot'])
        self.assertNotIn('concurrency', release['snapshot'])
        self.assertEqual('${{ !inputs.snapshot }}', release['goreleaser']['if'])
        self.assertEqual('write', release['goreleaser']['permissions']['contents'])
        docker = workflow('docker-ghcr-publish.yml')['jobs']
        self.assertEqual('${{ !inputs.push }}', docker['build']['if'])
        self.assertEqual('${{ inputs.push }}', docker['publish']['if'])
        self.assertTrue(suite['jobs']['go-snapshot']['with']['snapshot'])
        self.assertFalse(suite['jobs']['docker']['with']['push'])
        gate = workflow('repository-release-please.yml')['on']
        self.assertNotIn('pull_request', gate)
        self.assertEqual(['main'], gate['push']['branches'])
        release_gate = workflow('repository-release-please.yml')['jobs']
        self.assertEqual('release', release_gate['release']['with']['environment'])
        self.assertEqual('release', release_gate['move-major-tag']['environment'])

    def test_goreleaser_snapshot_and_publish_arguments_fail_closed(self):
        env = dict(SNAPSHOT='true', ARGS='release --clean', TAP_TOKEN='', APP_TOKEN='', TAP_OWNER='owner', TAP_REPO='tap', TAP_FAIL_IF_MISSING='true')
        self.okay(self.run_step('go-goreleaser.yml', 'Validate release authority', **env))
        for args in ['release --help', 'release -h', 'release --help=true', 'release -h=true']:
            with self.subTest(snapshot_help=args):
                self.assertNotEqual(0, self.run_step('go-goreleaser.yml', 'Validate release authority', **dict(env, ARGS=args)).returncode)
        for args in ['release --help=false --clean', 'release --release-notes "--help"']:
            self.okay(self.run_step('go-goreleaser.yml', 'Validate release authority', **dict(env, ARGS=args)))
        self.okay(self.run_step('go-goreleaser.yml', 'goreleaser-args', **env))
        self.assertIn('value=release --clean --snapshot --skip=publish', Path(self.env['GITHUB_OUTPUT']).read_text())
        self.assertNotEqual(0, self.run_step('go-goreleaser.yml', 'Validate release authority', **dict(env, SNAPSHOT='false', GITHUB_EVENT_NAME='pull_request')).returncode)
        self.assertNotEqual(0, self.run_step('go-goreleaser.yml', 'goreleaser-args', **dict(env, ARGS='release\nvalue=bad')).returncode)
        trusted = dict(env, SNAPSHOT='false', GITHUB_REF='refs/tags/v1.2.3')
        for args in ['release --snapshot', 'release --snapshot=true', 'release --auto-snapshot', 'release --skip=publish', 'release --skip homebrew,publish', 'release --skip=homebrew --skip=publish', 'release --skip=\'"publish",homebrew\'', 'release --help']:
            self.assertNotEqual(0, self.run_step('go-goreleaser.yml', 'Validate release authority', **dict(trusted, ARGS=args)).returncode, args)
        for args in ['release --clean', 'release --skip=homebrew', 'release --skip homebrew', 'release --snapshot=false --auto-snapshot=false', 'release --release-notes "--snapshot"']:
            self.okay(self.run_step('go-goreleaser.yml', 'Validate release authority', **dict(trusted, ARGS=args)))
        app = step('go-goreleaser.yml', 'app-token')
        self.assertTrue(app['continue-on-error'])
        self.okay(self.run_step('go-goreleaser.yml', 'goreleaser-args', **dict(trusted, TAP_TOKEN='fake-fallback-pat', APP_TOKEN='')))
        self.assertIn('tap_source=pat', Path(self.env['GITHUB_OUTPUT']).read_text())
        self.assertNotEqual(0, self.run_step('go-goreleaser.yml', 'goreleaser-args', **trusted).returncode)
        self.okay(self.run_step('go-goreleaser.yml', 'goreleaser-args', **dict(trusted, TAP_FAIL_IF_MISSING='false')))
        self.assertIn('--skip=homebrew', Path(self.env['GITHUB_OUTPUT']).read_text())

    def test_scanner_cache_only_reuses_exact_pinned_versions(self):
        pinned = workflow('go-security.yml')['on']['workflow_call']['inputs']['govulncheck-version']['default']
        assert_nonempty_pin(self, pinned, V_SEMVER_TAG, 'govulncheck-version')
        for version, cacheable in [(pinned, 'true'), ('latest', 'false'), ('main', 'false')]:
            Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
            self.okay(self.run_step('go-security.yml', 'scanner', VERSION=version))
            self.assertIn('cacheable=' + cacheable, Path(self.env['GITHUB_OUTPUT']).read_text())
        self.assertIn(str(self.root / 'govulncheck-bin'), Path(self.env['GITHUB_PATH']).read_text())
        restore = step('go-security.yml', 'scanner-cache')
        for dimension in ['runner.os', 'runner.arch', 'go-cache-metadata.outputs.version', 'inputs.govulncheck-version']:
            self.assertIn(dimension, restore['with']['key'])
        save = step('go-security.yml', 'Save pinned scanner binary')
        self.assertIn('inputs.save-cache', save['if'])
        self.assertIn('github.event.repository.default_branch', save['if'])

    def test_go_quoted_commands_and_arguments_are_preserved(self):
        self.stub('go', 'import json, sys\nprint(json.dumps(sys.argv[1:]))\n')
        result = self.run_step('go-ci.yml', 'build', BUILD_COMMAND='go build -ldflags "-s -w" ./...')
        self.okay(result)
        self.assertEqual(['build', '-ldflags', '-s -w', './...'], json.loads(result.stdout))
        result = self.run_step('go-ci.yml', 'test', TEST_COMMAND='', TEST_ARGS='-run "Test With Space" -count=1', RUN_RACE='true')
        self.okay(result)
        self.assertEqual(['test', '-race', '-run', 'Test With Space', '-count=1', './...'], json.loads(result.stdout))

    def test_aube_requested_scripts_and_lockfiles_fail_closed(self):
        args = dict(LOCKFILE_PATH='', REQUIRE_LOCKFILE='false', VERIFY_LOCKFILE='false', RUN_LINT='true', RUN_BUILD='false', RUN_TEST='false', TEST_SCRIPT='test')
        package = self.project / 'package.json'
        package.write_text('{')
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **args).returncode)
        package.write_text('{"scripts":{"test":"echo test"}}')
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **args).returncode)
        args['RUN_LINT'] = 'false'
        args['RUN_TEST'] = 'true'
        self.okay(self.run_step('aube-ci.yml', 'lockfile', **args))
        args['REQUIRE_LOCKFILE'] = 'true'
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **args).returncode)
        (self.project / 'package-lock.json').write_text('{}')
        subprocess.run(['git', 'init', '-q'], cwd=self.project, check=True)
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **args).returncode)
        subprocess.run(['git', 'add', 'package-lock.json'], cwd=self.project, check=True)
        self.okay(self.run_step('aube-ci.yml', 'lockfile', **args))
        subprocess.run(['git', 'add', 'package.json'], cwd=self.project, check=True)
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **dict(args, LOCKFILE_PATH='package.json')).returncode)
        for lockfile in [str(self.project / 'package-lock.json'), '../package-lock.json']:
            self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **dict(args, LOCKFILE_PATH=lockfile)).returncode)
        link = self.project / 'linked-lock.json'
        link.symlink_to(self.project / 'package-lock.json')
        subprocess.run(['git', 'add', 'linked-lock.json'], cwd=self.project, check=True)
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **dict(args, LOCKFILE_PATH='linked-lock.json')).returncode)
        (self.project / 'yarn.lock').write_text('')
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **args).returncode)
        (self.project / 'yarn.lock').unlink()
        (self.project / 'package.json').write_text('{"scripts":{"--help":"echo skipped"}}')
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **dict(args, TEST_SCRIPT='--help')).returncode)

    def test_aube_accepts_tracked_workspace_root_lockfile_and_rejects_escape(self):
        def git(*args):
            return subprocess.run(['git', *args], cwd=self.root, check=True, capture_output=True)
        git('init', '-q')
        (self.project / 'package.json').write_text('{"scripts":{"test":"echo okay"}}')
        lockfile = self.root / 'pnpm-lock.yaml'
        lockfile.write_text('lockfileVersion: 9')
        git('add', '.')
        args = dict(LOCKFILE_PATH='../pnpm-lock.yaml', REQUIRE_LOCKFILE='true', VERIFY_LOCKFILE='true', RUN_LINT='false', RUN_BUILD='false', RUN_TEST='true', TEST_SCRIPT='test')
        self.okay(self.run_step('aube-ci.yml', 'lockfile', **args))
        values = dict(line.split('=', 1) for line in Path(self.env['GITHUB_OUTPUT']).read_text().splitlines())
        self.okay(self.run_step('aube-ci.yml', 'Verify lockfile is unchanged', LOCKFILE=values['lockfile'], EXPECTED_SHA256=values['sha256'], EXPECTED_EXECUTABLE=values['executable']))
        lockfile.write_text('changed')
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'Verify lockfile is unchanged', LOCKFILE=values['lockfile'], EXPECTED_SHA256=values['sha256'], EXPECTED_EXECUTABLE=values['executable']).returncode)
        with tempfile.TemporaryDirectory() as outside:
            external = Path(outside) / 'pnpm-lock.yaml'
            external.write_text('outside')
            for path in [str(external), os.path.relpath(external, self.project)]:
                self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **dict(args, LOCKFILE_PATH=path)).returncode)
            lockfile.unlink()
            lockfile.symlink_to(external)
            self.assertNotEqual(0, self.run_step('aube-ci.yml', 'lockfile', **args).returncode)

    def test_aube_lockfile_check_detects_committed_or_index_hidden_changes(self):
        import hashlib
        lockfile = self.project / 'package-lock.json'
        lockfile.write_text('{}')
        def git(*args):
            return subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', '-c', 'commit.gpgsign=false', *args], cwd=self.project, check=True, capture_output=True)
        git('init', '-q')
        git('add', 'package-lock.json')
        git('commit', '-qm', 'baseline')
        args = dict(LOCKFILE='package-lock.json', EXPECTED_SHA256=hashlib.sha256(b'{}').hexdigest(), EXPECTED_EXECUTABLE='false')
        self.okay(self.run_step('aube-ci.yml', 'Verify lockfile is unchanged', **args))
        original_mode = lockfile.stat().st_mode
        lockfile.chmod(original_mode | 0o100)
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'Verify lockfile is unchanged', **args).returncode)
        lockfile.chmod(original_mode)
        lockfile.write_text('{"changed":true}')
        git('add', 'package-lock.json')
        git('commit', '-qm', 'installation changed HEAD')
        self.assertEqual(b'', git('status', '--porcelain').stdout)
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'Verify lockfile is unchanged', **args).returncode)
        for flag in ['--assume-unchanged', '--skip-worktree']:
            git('update-index', flag, 'package-lock.json')
            lockfile.write_text('{"hidden":true}')
            self.assertEqual(b'', git('status', '--porcelain').stdout)
            self.assertNotEqual(0, self.run_step('aube-ci.yml', 'Verify lockfile is unchanged', **args).returncode)
        lockfile.unlink()
        target = self.project / 'outside-lock.json'
        target.write_text('{}')
        lockfile.symlink_to(target)
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'Verify lockfile is unchanged', **args).returncode)

    def test_aube_coverage_requires_unique_name_and_can_upload_build_output(self):
        self.assertNotEqual(0, self.run_step('aube-ci.yml', 'paths', COVERAGE_PATHS='coverage.out', FAILURE_PATHS='', COVERAGE_NAME='').returncode)
        self.okay(self.run_step('aube-ci.yml', 'paths', COVERAGE_PATHS='coverage.out', FAILURE_PATHS='', COVERAGE_NAME='package-a-coverage'))
        upload = step('aube-ci.yml', 'Upload coverage')
        self.assertIn("steps.install.outcome == 'success'", upload['if'])
        self.assertNotIn('steps.test.outcome', upload['if'])
        self.assertEqual('', workflow('aube-ci.yml')['on']['workflow_call']['inputs']['coverage-artifact-name']['default'])

    def test_go_rejects_whitespace_only_check_overrides(self):
        args = dict(RUN_TEST='false', RUN_VET='false', RUN_FMT='false')
        for command in ['', '   ', '\t\n']:
            self.assertNotEqual(0, self.run_step('go-ci.yml', 'Require a Go check', BUILD_COMMAND=command, **args).returncode)
        self.okay(self.run_step('go-ci.yml', 'Require a Go check', BUILD_COMMAND='go build ./...', **args))
        self.assertNotEqual(0, self.run_step('go-ci.yml', 'test', TEST_COMMAND=' \t\n', TEST_ARGS='', RUN_RACE='false').returncode)

    def test_aube_build_env_cannot_change_workflow_control(self):
        self.stub('aube', 'import os\nprint(os.environ.get("URL"))\n')
        self.okay(self.run_step('aube-ci.yml', 'build', SCRIPT_NAME='build', BUILD_ENV='URL=https://example.test?a=b\n'))
        for value in ['SCRIPT_NAME=test', 'PATH=bad', 'GITHUB_TOKEN=bad', 'NODE_AUTH_TOKEN=bad', 'no equals']:
            self.assertNotEqual(0, self.run_step('aube-ci.yml', 'build', SCRIPT_NAME='build', BUILD_ENV=value).returncode)

    def test_aube_authentication_reaches_every_requested_command(self):
        self.stub('aube', 'import json, os, sys\nprint(json.dumps([sys.argv[1:], os.environ.get("NODE_AUTH_TOKEN")]))\n')
        for identity, args in [('install', ['ci']), ('lint', ['run', 'lint']), ('build', ['run', 'build']), ('test', ['run', 'custom-test'])]:
            with self.subTest(step=identity):
                config = step('aube-ci.yml', identity)
                self.assertEqual('${{ secrets.node_auth_token || github.token }}', config['env'].get('NODE_AUTH_TOKEN'))
                for token in ['fake-github-token', 'fake-registry-token']:
                    result = self.run_step('aube-ci.yml', identity, SCRIPT_NAME='custom-test' if identity == 'test' else identity, BUILD_ENV='', INSTALL_COMMAND='', NODE_AUTH_TOKEN=token)
                    self.okay(result)
                    self.assertEqual([args, token], json.loads(result.stdout))

    def test_infra_repository_resolution_never_normalizes_an_invalid_target(self):
        for target, expected in [('infra', 'default-owner/infra'), ('owner/repo-name', 'owner/repo-name')]:
            Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
            self.okay(self.run_step('request-infra-deploy.yml', 'resolve', DEFAULT_OWNER='default-owner', INPUT_INFRA_REPO=target))
            self.assertIn('infra_full_name=' + expected + '\n', Path(self.env['GITHUB_OUTPUT']).read_text())
        for target in ['owner/middle/name', 'owner//name', '/name', 'owner/', '', 'owner/repo name']:
            with self.subTest(target=target):
                Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
                result = self.run_step('request-infra-deploy.yml', 'resolve', DEFAULT_OWNER='default-owner', INPUT_INFRA_REPO=target)
                self.assertNotEqual(0, result.returncode)
                self.assertFalse(Path(self.env['GITHUB_OUTPUT']).exists())

    def docker_env(self, **changes):
        defaults = dict(IMAGE_NAME='', CONTEXT='.', DOCKERFILE='', PLATFORMS='linux/amd64', CACHE_SCOPE='', TAG='', PUSH='false', LOAD='false', OUTPUTS='', DEFAULT_BRANCH='main')
        return dict(defaults, **changes)

    def test_docker_cache_restores_and_writes_respect_trust_and_opt_out(self):
        build = step('docker-ghcr-publish.yml', 'build')['with']
        context = SimpleNamespace(image=SimpleNamespace(outputs=SimpleNamespace(scope='fixture')))
        for event, ref, source, cache, save, push, restore, write in [
            ('pull_request', 'refs/pull/1/merge', 'fork/project', True, True, False, False, False),
            ('pull_request_target', 'refs/heads/main', 'fork/project', True, True, False, False, False),
            ('pull_request', 'refs/pull/1/merge', 'owner/project', True, True, False, True, False),
            ('push', 'refs/heads/main', 'owner/project', True, False, False, True, False),
            ('push', 'refs/heads/main', 'owner/project', True, True, False, True, True),
            ('workflow_dispatch', 'refs/heads/main', 'owner/project', True, True, False, True, True),
            ('workflow_dispatch', 'refs/heads/feature', 'owner/project', True, True, False, True, False),
            ('push', 'refs/heads/feature', 'owner/project', True, True, False, True, False),
            ('push', 'refs/tags/v1.0.0', 'owner/project', True, False, True, True, True),
            ('push', 'refs/heads/main', 'owner/project', False, True, True, False, False),
        ]:
            with self.subTest(event=event, ref=ref, cache=cache, save=save, push=push):
                inputs = {'cache': cache, 'save-cache': save, 'push': push}
                for key, expected in [('cache-from', restore), ('cache-to', write)]:
                    result = expression(build[key], event=event, ref=ref, source=source, steps_context=context, **inputs)
                    self.assertEqual('type=gha,' in result, expected, result)
        self.assertFalse(workflow('contract-tests.yml')['jobs']['docker-export']['with']['cache'])

    def test_docker_prereleases_do_not_tag_latest_or_install_unneeded_qemu(self):
        self.okay(self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(TAG='v2.1.0', PUSH='true', GITHUB_REF='refs/tags/v2.1.0')))
        for ref in ['refs/tags/v9.9.9', 'refs/heads/main']:
            self.assertNotEqual(0, self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(TAG='v2.1.0', PUSH='true', GITHUB_REF=ref)).returncode)
        self.okay(self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(TAG='v2.1.0-rc.1')))
        output = Path(self.env['GITHUB_OUTPUT']).read_text()
        self.assertIn('stable=false', output)
        self.assertIn('emulate=false', output)
        self.okay(self.run_step('docker-ghcr-publish.yml', 'rules', CUSTOM_TAGS='', TAG='v2.1.0-rc.1', STABLE='false'))
        self.assertIn('value=latest,enable=false', Path(self.env['GITHUB_OUTPUT']).read_text())
        for changes in [dict(GITHUB_EVENT_NAME='pull_request', PUSH='true'), dict(PLATFORMS='linux/amd64,linux/arm64', LOAD='true'), dict(TAG='injected,enable=true')]:
            self.assertNotEqual(0, self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(**changes)).returncode)
        for image in ['ghcr.io/owner//image', 'ghcr.io/owner/image/', 'ghcr.io/image', 'ghcr.io/-owner/image', 'ghcr.io/owner/image-', 'ghcr.io/owner/im..age']:
            with self.subTest(image=image):
                self.assertNotEqual(0, self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(IMAGE_NAME=image)).returncode)
        for image in ['ghcr.io/owner/image', 'ghcr.io/owner/nested/image', 'ghcr.io/owner/image__name']:
            self.okay(self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(IMAGE_NAME=image)))
        for tag in ['v01.2.3', 'v1.02.3', 'v1.2.03', 'v1.2.3-01', 'v1.2.3-rc..1', 'v1.2.3+build..id']:
            self.assertNotEqual(0, self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(TAG=tag)).returncode, tag)
        for tag in ['v0.0.0', '1.2.3-0', 'v1.2.3-rc.1+build.00', 'v1.2.3-01a']:
            self.okay(self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(TAG=tag)))
        jobs = workflow('docker-ghcr-publish.yml')['jobs']
        self.assertEqual({'contents': 'read'}, jobs['build']['permissions'])
        self.assertEqual('write', jobs['publish']['permissions']['packages'])
        self.assertEqual('max', jobs['publish']['concurrency']['queue'])
        self.assertFalse(jobs['publish']['concurrency']['cancel-in-progress'])
        build = step('docker-ghcr-publish.yml', 'build')['with']
        self.assertEqual("${{ !inputs.load && steps.image.outputs.docker_exporter != 'true' && inputs.provenance }}", build['provenance'])
        self.assertEqual("${{ !inputs.load && steps.image.outputs.docker_exporter != 'true' && inputs.sbom }}", build['sbom'])
        for outputs, docker in [('', False), ('type=oci,dest=image.tar', False), ('type=docker,dest=image.tar', True), ('type=local,dest=out\ntype=docker,dest="image,archive.tar"', True)]:
            Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
            self.okay(self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(OUTPUTS=outputs)))
            self.assertIn('docker_exporter=' + str(docker).lower(), Path(self.env['GITHUB_OUTPUT']).read_text())
        self.assertNotEqual(0, self.run_step('docker-ghcr-publish.yml', 'image', **self.docker_env(OUTPUTS='type=docker,dest=image.tar', PLATFORMS='linux/amd64,linux/arm64')).returncode)
        contract = workflow('docker-ghcr-publish.yml')['on']['workflow_call']['inputs']
        self.assertTrue(contract['provenance']['default'])
        self.assertTrue(contract['sbom']['default'])
        self.assertNotIn('provenance', workflow('contract-tests.yml')['jobs']['docker']['with'])
        self.assertNotIn('sbom', workflow('contract-tests.yml')['jobs']['docker']['with'])

    def test_infra_dispatch_passes_generated_payload_to_curl(self):
        self.stub('curl', "import json, os, pathlib, sys\na=sys.argv\nbody=a[a.index('--data-binary')+1]\nassert body.startswith('@')\npathlib.Path(os.environ['RUNNER_TEMP'], 'sent-payload.json').write_text(pathlib.Path(body[1:]).read_text())\npathlib.Path(os.environ['RUNNER_TEMP'], 'request.json').write_text(json.dumps(a))\n")
        for run in ['0', '12345678901234567890']:
            self.okay(self.run_step('request-infra-deploy.yml', 'dispatch', APP_NAME='test-app', GH_TOKEN='test-token', INFRA_NAME='infra', INFRA_OWNER='owner', SOURCE_REF='refs/heads/main', SOURCE_REPO='owner/project', SOURCE_SHA='a' * 40, ARTIFACT_RUN_ID=run, ARTIFACT_NAME='build' if run != '0' else '', ARTIFACT_DIGEST='b' * 64 if run != '0' else ''))
            body = json.loads((self.root / 'sent-payload.json').read_text())
            self.assertEqual('deploy-app', body['event_type'])
            payload = body['client_payload']
            self.assertEqual('test-app', payload['app'])
            self.assertEqual('a' * 40, payload['source_sha'])
            if run == '0':
                self.assertNotIn('artifact_run_id', payload)
            else:
                self.assertEqual(int(run), payload['artifact_run_id'])
                self.assertIsInstance(payload['artifact_run_id'], int)
                self.assertEqual('build', payload['artifact_name'])
                self.assertEqual('b' * 64, payload['artifact_digest'])
            request = json.loads((self.root / 'request.json').read_text())
            self.assertIn('https://api.github.com/repos/owner/infra/dispatches', request)

    def test_pages_rejects_untrusted_source_and_command_injection(self):
        args = dict(PROJECT='site', DIRECTORY='.', BRANCH='', DEFAULT_BRANCH='main')
        self.okay(self.run_step('cloudflare-pages-deploy.yml', 'source', **args))
        for changes in [dict(PROJECT='site;id'), dict(DIRECTORY='../escape'), dict(DIRECTORY='--help'), dict(BRANCH='main --extra'), dict(GITHUB_EVENT_NAME='pull_request')]:
            self.assertNotEqual(0, self.run_step('cloudflare-pages-deploy.yml', 'source', **dict(args, **changes)).returncode)
        job = workflow('cloudflare-pages-deploy.yml')['jobs']['deploy']
        self.assertEqual({'contents': 'read'}, job['permissions'])
        self.assertEqual('${{ steps.deploy.outputs.deployment-url }}', job['outputs']['deployment_url'])
        self.assertEqual(job['outputs']['deployment_url'], job['environment']['url'])
        self.assertFalse(any(s.get('name') in ['Build', 'Install dependencies'] for s in job['steps']))
        self.assertNotIn('inputs.environment', job['concurrency']['group'])

    def test_homebrew_quotes_ruby_and_accepts_one_platform(self):
        self.stub('gh', "import json, os, pathlib, sys\na=sys.argv\nif a[1:3] == ['repo', 'view']: print(json.dumps({'visibility': os.environ.get('VISIBILITY', 'PUBLIC')}))\nelse: pathlib.Path(a[a.index('--dir')+1], a[a.index('--pattern')+1]).write_bytes(b'asset')\n")
        env = dict(SOURCE_REPO='owner/project', TAP_REPO='owner/tap', TAG='v1.2.3', FORMULA_NAME='tool', CLASS_NAME='Tool', DESC='Say "hello" #{raise "boom"} and it\'s fine', HOMEPAGE='https://example.test', LICENSE='MIT', BINARY='tool', TEST_ARGS='--version "quoted arg"', ARCHIVE_X86_64_MACOS='tool.tar.gz', ARCHIVE_AARCH64_MACOS='', ARCHIVE_X86_64_LINUX='', ARCHIVE_AARCH64_LINUX='', GITHUB_REF='refs/tags/v1.2.3')
        self.okay(self.run_step('homebrew-formula.yml', 'formula', **env))
        formula = (self.root / 'tool.rb').read_text()
        self.assertIn('on_intel do', formula)
        self.assertNotIn('on_linux do', formula)
        self.assertIn("'--version', 'quoted arg'", formula)
        self.assertIn("it\\'s fine", formula)
        self.okay(self.run_step('homebrew-formula.yml', 'formula', **dict(env, BINARY='dist/tool')))
        nested_formula = (self.root / 'tool.rb').read_text()
        self.assertIn("bin.install 'dist/tool'", nested_formula)
        self.assertIn("system bin/'tool'", nested_formula)
        self.assertNotIn("system bin/'dist/tool'", nested_formula)
        self.assertNotEqual(0, self.run_step('homebrew-formula.yml', 'formula', **dict(env, CLASS_NAME='Tool;raise')).returncode)
        for change in [dict(GITHUB_REF='refs/tags/v9.9.9'), dict(BINARY='.'), dict(BINARY='./')]:
            self.assertNotEqual(0, self.run_step('homebrew-formula.yml', 'formula', **dict(env, **change)).returncode)
        for visibility in ['PRIVATE', 'INTERNAL', 'unknown']:
            (self.root / 'tool.rb').unlink(missing_ok=True)
            shutil.rmtree(self.root / 'homebrew-assets', ignore_errors=True)
            result = self.run_step('homebrew-formula.yml', 'formula', **dict(env, VISIBILITY=visibility))
            self.assertNotEqual(0, result.returncode)
            self.assertIn('public source repository', result.stderr)
            self.assertFalse((self.root / 'tool.rb').exists())
            self.assertFalse((self.root / 'homebrew-assets').exists())

    def test_homebrew_token_uses_client_id_without_changing_the_caller_input(self):
        for name in ('homebrew-formula.yml', 'go-goreleaser.yml'):
            with self.subTest(workflow=name):
                inputs = step(name, 'app-token')['with']
                self.assertNotIn('app-id', inputs)
                self.assertEqual('${{ inputs.tap-app-id }}', inputs['client-id'])

    def test_homebrew_prefers_an_app_token_and_falls_back_to_a_pat(self):
        def outputs():
            return dict(line.split('=', 1) for line in (self.root / 'outputs').read_text().splitlines())

        # A minted App token wins over a PAT, and is masked in the log.
        result = self.run_step('homebrew-formula.yml', 'auth', MINTED='ghs_minted', PAT='ghp_pat', REQUIRED='true')
        self.okay(result)
        self.assertEqual({'status': 'ready', 'token': 'ghs_minted'}, outputs())
        self.assertIn('::add-mask::ghs_minted', result.stdout)

        # A failed mint degrades to the PAT instead of blocking the release.
        result = self.run_step('homebrew-formula.yml', 'auth', MINTED='', PAT='ghp_pat', REQUIRED='true')
        self.okay(result)
        self.assertEqual({'status': 'ready', 'token': 'ghp_pat'}, outputs())

        # No credential at all is fatal when the caller requires publication.
        (self.root / 'outputs').unlink(missing_ok=True)
        result = self.run_step('homebrew-formula.yml', 'auth', MINTED='', PAT='', REQUIRED='true')
        self.assertNotEqual(0, result.returncode)
        self.assertIn('No tap credential', result.stdout)
        self.assertFalse((self.root / 'outputs').exists())

        # ...and a skippable warning when it does not.
        result = self.run_step('homebrew-formula.yml', 'auth', MINTED='', PAT='', REQUIRED='false')
        self.okay(result)
        self.assertEqual('skipped', outputs()['status'])
        self.assertIn('no publishing token', result.stdout)

    def test_homebrew_app_token_is_optional_and_needs_an_owner_qualified_tap(self):
        def outputs():
            return dict(line.split('=', 1) for line in (self.root / 'outputs').read_text().splitlines())

        # Credential steps stay out of the way unless the run is a trusted tag
        # release *and* an App is configured.
        def trusted(value):
            return SimpleNamespace(authority=SimpleNamespace(outputs=SimpleNamespace(trusted=value)))
        for identity in ['tap', 'app-token']:
            guard = step('homebrew-formula.yml', identity)['if']
            with self.subTest(step=identity):
                self.assertEqual('True', expression(guard, steps_context=trusted('true'), **{'tap-app-id': '5152057'}))
                self.assertEqual('False', expression(guard, steps_context=trusted('true'), **{'tap-app-id': ''}))
                self.assertEqual('False', expression(guard, steps_context=trusted('false'), **{'tap-app-id': '5152057'}))

        self.okay(self.run_step('homebrew-formula.yml', 'tap', TAP_REPO='matt-riley/homebrew-tools'))
        self.assertEqual({'owner': 'matt-riley', 'name': 'homebrew-tools'}, outputs())

        # The token is scoped to one repository, so the split must be exact.
        for bad in ['homebrew-tools', 'owner/', '/name', 'a/b/c']:
            with self.subTest(tap_repo=bad):
                (self.root / 'outputs').unlink(missing_ok=True)
                result = self.run_step('homebrew-formula.yml', 'tap', TAP_REPO=bad)
                self.assertNotEqual(0, result.returncode)
                self.assertIn('must be exactly owner/name', result.stdout)

    def test_homebrew_checks_release_authority_before_minting_a_token(self):
        """A write token must never be minted for a run that cannot publish."""
        steps = {s.get('id', s.get('name')): s for job in workflow('homebrew-formula.yml')['jobs'].values() for s in job.get('steps', [])}
        order = [s.get('id', s.get('name')) for job in workflow('homebrew-formula.yml')['jobs'].values() for s in job.get('steps', [])]
        for gated in ['tap', 'app-token', 'auth']:
            self.assertLess(order.index('authority'), order.index(gated), gated)
        for gated in ['tap', 'app-token']:
            self.assertIn("steps.authority.outputs.trusted == 'true'", steps[gated]['if'])

    def test_homebrew_release_authority_accepts_only_matching_tag_releases(self):
        def trusted():
            return dict(line.split('=', 1) for line in (self.root / 'outputs').read_text().splitlines())['trusted']

        accepted = [
            dict(GITHUB_EVENT_NAME='push', GITHUB_REF='refs/tags/v1.2.3', TAG='v1.2.3'),
            dict(GITHUB_EVENT_NAME='release', GITHUB_REF='refs/tags/v1.2.3', TAG='v1.2.3'),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF='refs/tags/1.2.3-rc.1', TAG='1.2.3-rc.1'),
        ]
        for env in accepted:
            with self.subTest(env=env):
                (self.root / 'outputs').unlink(missing_ok=True)
                self.okay(self.run_step('homebrew-formula.yml', 'authority', **env))
                self.assertEqual('true', trusted())

        rejected = [
            dict(GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/main', TAG='v1.2.3'),
            dict(GITHUB_EVENT_NAME='pull_request', GITHUB_REF='refs/tags/v1.2.3', TAG='v1.2.3'),
            dict(GITHUB_EVENT_NAME='push', GITHUB_REF='refs/tags/v1.2.3', TAG='v9.9.9'),
            dict(GITHUB_EVENT_NAME='push', GITHUB_REF='refs/tags/v1.2.3', TAG='not-a-version'),
            dict(GITHUB_EVENT_NAME='push', GITHUB_REF='refs/tags/v1.2.3\nother', TAG='v1.2.3\nother'),
        ]
        for env in rejected:
            with self.subTest(env=env):
                (self.root / 'outputs').unlink(missing_ok=True)
                self.okay(self.run_step('homebrew-formula.yml', 'authority', **env))
                self.assertEqual('false', trusted())

    def test_homebrew_consumers_use_the_resolved_credential(self):
        """The PAT secret must not reach checkout or push once auth resolves one."""
        steps = {s.get('id', s.get('name')): s for job in workflow('homebrew-formula.yml')['jobs'].values() for s in job.get('steps', [])}
        self.assertEqual('${{ steps.auth.outputs.token }}', steps['Checkout tap']['with']['token'])
        self.assertEqual('${{ steps.auth.outputs.token }}', steps['publish']['env']['PUSH_TOKEN'])
        for name, script in steps.items():
            if name == 'auth':
                continue
            self.assertNotIn('secrets.homebrew-tap-token', json.dumps(script), name)

    def test_homebrew_retries_other_formula_updates_and_preserves_conflicts(self):
        real_git = shutil.which('git')
        def git(*args, cwd=None):
            return subprocess.check_output([real_git, *args], cwd=cwd, text=True, stderr=subprocess.STDOUT)
        for conflict, races in [(False, 1), (False, 3), (False, 4), (True, 1)]:
            with self.subTest(conflict=conflict, races=races):
                scenario = f'{conflict}-{races}'
                remote = self.root / f'tap-{scenario}.git'
                git('init', '--bare', '-q', str(remote))
                git('--git-dir', str(remote), 'symbolic-ref', 'HEAD', 'refs/heads/main')
                self.project = self.root / f'writer-{scenario}'
                self.project.mkdir()
                git('init', '-q', '-b', 'main', cwd=self.project)
                for key, value in [('user.name', 'Test'), ('user.email', 'test@example.test'), ('commit.gpgsign', 'false')]:
                    git('config', key, value, cwd=self.project)
                (self.project / 'Formula').mkdir()
                (self.project / 'Formula/tool.rb').write_text('before\n')
                git('add', '.', cwd=self.project)
                git('commit', '-qm', 'initial', cwd=self.project)
                git('remote', 'add', 'origin', str(remote), cwd=self.project)
                git('push', '-q', 'origin', 'main', cwd=self.project)
                git('fetch', '--depth=1', 'origin', 'main', cwd=self.project)
                self.assertTrue((self.project / '.git/shallow').exists())
                other = self.root / f'other-{scenario}'
                git('clone', '-q', str(remote), str(other))
                for key, value in [('user.name', 'Other'), ('user.email', 'other@example.test'), ('commit.gpgsign', 'false')]:
                    git('config', key, value, cwd=other)
                competitor_file = 'tool.rb' if conflict else 'other.rb'
                (other / 'Formula' / competitor_file).write_text('competing update\n')
                git('add', '.', cwd=other)
                git('commit', '-qm', 'competing update', cwd=other)
                (self.root / 'tool.rb').write_text('our update\n')
                marker = self.root / f'raced-{scenario}'
                self.stub('git', f'''import os, pathlib, subprocess, sys
a = sys.argv[1:]
marker = pathlib.Path({str(marker)!r})
count = int(marker.read_text()) if marker.exists() else 0
if 'push' in a and count < {races}:
    if count:
        pathlib.Path({str(other / 'Formula' / competitor_file)!r}).write_text('competing update ' + str(count + 1) + '\\n')
        subprocess.run([{real_git!r}, 'add', '.'], cwd={str(other)!r}, check=True)
        subprocess.run([{real_git!r}, 'commit', '-qm', 'another competing update'], cwd={str(other)!r}, check=True)
    marker.write_text(str(count + 1))
    subprocess.run([{real_git!r}, 'push', '-q', 'origin', 'main'], cwd={str(other)!r}, check=True)
os.execv({real_git!r}, [{real_git!r}] + a)
''')
                result = self.run_step('homebrew-formula.yml', 'publish', FORMULA_NAME='tool', TAG='v1.0.0', PUSH_TOKEN='')
                self.assertEqual(not conflict and races <= 3, result.returncode == 0, result.stdout + result.stderr)
                self.assertTrue(marker.exists())
                self.assertEqual('competing update\n' if races == 1 else f'competing update {races}\n', git('--git-dir', str(remote), 'show', 'main:Formula/' + competitor_file))
                if conflict:
                    self.assertIn('conflicts with this formula', result.stdout)
                elif races <= 3:
                    self.assertEqual('our update\n', git('--git-dir', str(remote), 'show', 'main:Formula/tool.rb'))
                else:
                    self.assertIn('publication retry limit reached', result.stdout)
                    self.assertEqual('before\n', git('--git-dir', str(remote), 'show', 'main:Formula/tool.rb'))
                (self.bin / 'git').unlink()

    def test_pnpm_sync_requires_a_declared_or_explicit_version_before_setup(self):
        package = self.project / 'package.json'
        args = dict(PREFIX='release-please--', LOCKFILE='pnpm-lock.yaml', PNPM_VERSION='', WORKING_DIR=self.project.name)
        for manager, explicit, valid in [('', '', False), ('npm@10', '', False), ('pnpm@', '', False), ('pnpm@garbage', '', False), ('pnpm@10', '', False), ('pnpm@01.0.0', '', False), ('pnpm@10.0.0-01', '', False), ('pnpm@10.0.0', '', True), ('pnpm@10.0.0-rc.1', '', True), ('pnpm@10.0.0+sha512.abcd', '', True), ('', '10.0.0', True), ('', '^10.0.0', True), ('', 'latest', True)]:
            package.write_text(json.dumps({'packageManager': manager}))
            result = self.run_step('pnpm-lockfile-sync.yml', 'Validate sync inputs', **dict(args, PNPM_VERSION=explicit))
            self.assertEqual(valid, result.returncode == 0, result.stdout + result.stderr)
            if not valid:
                self.assertIn('Set pnpm-version', result.stderr)

    def test_pnpm_generation_validates_project_before_reading_package_json(self):
        (self.project / 'package.json').write_text('{"packageManager":"pnpm@10.0.0"}')
        args = dict(PREFIX='release-please--', LOCKFILE='pnpm-lock.yaml', PNPM_VERSION='', WORKING_DIR=self.project.name)
        self.okay(self.run_step('pnpm-lockfile-sync.yml', 'Validate sync inputs', **args))
        (self.root / 'linked').symlink_to(self.project)
        self.okay(self.run_step('pnpm-lockfile-sync.yml', 'Validate sync inputs', **dict(args, WORKING_DIR='linked')))
        with tempfile.TemporaryDirectory() as outside:
            (Path(outside) / 'package.json').write_text('{broken JSON')
            (self.root / 'escape').symlink_to(outside)
            (self.project / 'package.json').unlink()
            (self.project / 'package.json').symlink_to(Path(outside) / 'package.json')
            for directory in [outside, '../outside', '.git', 'escape', self.project.name]:
                for version in ['', '10.0.0']:
                    result = self.run_step('pnpm-lockfile-sync.yml', 'Validate sync inputs', **dict(args, WORKING_DIR=directory, PNPM_VERSION=version))
                    self.assertNotEqual(0, result.returncode)
                    self.assertNotIn('JSONDecodeError', result.stderr, 'outside package.json was read before containment validation')

    def test_lockfile_sync_rejects_spoofed_release_branch_authors(self):
        jobs = workflow('pnpm-lockfile-sync.yml')['jobs']
        generate = jobs.get('generate', jobs.get('sync-lockfile'))
        guard = generate['if']
        author_input = workflow('pnpm-lockfile-sync.yml')['on']['workflow_call']['inputs']['release-pr-author']
        self.assertTrue(author_input['required'])
        self.assertNotIn('default', author_input)
        inputs = {'release-branch-prefix': 'release-please--', 'release-pr-author': 'github-actions[bot]'}
        for event, source, head, author, allowed in [('pull_request', 'owner/project', 'release-please--main', 'github-actions[bot]', True), ('pull_request', 'owner/project', 'release-please--main', 'contributor', False), ('pull_request', 'fork/project', 'release-please--main', 'github-actions[bot]', False), ('pull_request', 'owner/project', 'feature', 'github-actions[bot]', False), ('pull_request_target', 'owner/project', 'release-please--main', 'github-actions[bot]', False)]:
            self.assertEqual(str(allowed), expression(guard, event=event, source=source, head_ref=head, author=author, **inputs))
        self.assertEqual('True', expression(guard, event='pull_request', author='release-app[bot]', **dict(inputs, **{'release-pr-author': 'release-app[bot]'})))

    def test_lockfile_generation_has_no_publication_credentials(self):
        jobs = workflow('pnpm-lockfile-sync.yml')['jobs']
        self.assertIn('generate', jobs)
        self.assertEqual({'contents': 'read'}, jobs['generate']['permissions'])
        self.assertNotIn('secrets.token', json.dumps(jobs['generate']))
        publisher = jobs['publish']
        self.assertEqual('generate', publisher['needs'])
        self.assertEqual({'contents': 'read'}, publisher['permissions'])
        self.assertEqual('ubuntu-latest', workflow('pnpm-lockfile-sync.yml')['on']['workflow_call']['inputs']['publish-runner']['default'])
        self.assertEqual('${{ github.event.pull_request.head.sha }}', step('pnpm-lockfile-sync.yml', 'Checkout publication source')['with']['ref'])
        self.assertIn('mkdtemp', step('pnpm-lockfile-sync.yml', 'workspace')['run'])
        self.assertFalse(any('Install' in s.get('name', '') or s.get('name') == 'Update lockfile' for s in publisher['steps']))
        token_steps = [s for s in publisher['steps'] if 'secrets.token' in json.dumps(s)]
        self.assertEqual(['push'], [s['id'] for s in token_steps])

    def test_lockfile_publisher_disables_preinstalled_git_hooks(self):
        remote = self.root / 'hook-remote.git'
        subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
        (self.project / 'pnpm-lock.yaml').write_text('before')
        for command in [['init', '-q'], ['config', 'user.name', 'Test'], ['config', 'user.email', 'test@example.test'], ['config', 'commit.gpgsign', 'false'], ['add', '.'], ['commit', '-qm', 'initial'], ['remote', 'add', 'origin', str(remote)]]:
            subprocess.run(['git'] + command, cwd=self.project, check=True)
        subprocess.run(['git', 'push', '-q', 'origin', 'HEAD:refs/heads/release-please--main'], cwd=self.project, check=True)
        hooks = self.project / 'hostile-hooks'
        hooks.mkdir()
        marker = self.root / 'token-leak'
        for name in ['pre-commit', 'pre-push']:
            hook = hooks / name
            hook.write_text('#!/bin/sh\nprintf %s "$PUSH_TOKEN" > ' + str(marker) + '\n')
            hook.chmod(0o755)
        subprocess.run(['git', 'config', 'core.hooksPath', str(hooks)], cwd=self.project, check=True)
        imported = self.root / 'imported'
        imported.mkdir()
        (imported / 'lockfile').write_text('after')
        (self.project / 'pnpm-lock.yaml').write_text('after')
        self.okay(self.run_step('pnpm-lockfile-sync.yml', 'push', HEAD_REF='release-please--main', COMMIT_MESSAGE='sync', LOCKFILE='pnpm-lock.yaml', PUSH_TOKEN='fixture-secret', WORKING_DIR='.', IMPORT_DIR=str(imported)))
        self.assertFalse(marker.exists(), 'publication ran a Git hook with the push token')

    def test_lockfile_publisher_isolates_python_from_checked_out_modules(self):
        remote = self.root / 'module-remote.git'
        subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
        marker = self.root / 'python-token-leak'
        (self.project / 'pathlib.py').write_text('import os\nopen(' + repr(str(marker)) + ', "w").write(os.environ.get("PUSH_TOKEN", ""))\n')
        (self.project / 'pnpm-lock.yaml').write_text('before')
        for command in [['init', '-q'], ['config', 'user.name', 'Test'], ['config', 'user.email', 'test@example.test'], ['config', 'commit.gpgsign', 'false'], ['add', '.'], ['commit', '-qm', 'initial'], ['remote', 'add', 'origin', str(remote)]]:
            subprocess.run(['git'] + command, cwd=self.project, check=True)
        subprocess.run(['git', 'push', '-q', 'origin', 'HEAD:refs/heads/release-please--main'], cwd=self.project, check=True)
        imported = self.root / 'imported'
        imported.mkdir()
        (imported / 'lockfile').write_text('after')
        result = self.run_step('pnpm-lockfile-sync.yml', 'push', HEAD_REF='release-please--main', COMMIT_MESSAGE='sync', LOCKFILE='pnpm-lock.yaml', PUSH_TOKEN='fixture-secret', WORKING_DIR='.', IMPORT_DIR=str(imported))
        self.assertFalse(marker.exists(), 'Python imported checked-out code with the push token')
        self.okay(result)

    def test_lockfile_publication_rejects_moved_deleted_or_rewound_branches(self):
        real_git = shutil.which('git')
        def git(*args):
            return subprocess.check_output([real_git, *args], cwd=self.project, text=True, stderr=subprocess.STDOUT).strip()
        remote = self.root / 'race-remote.git'
        git('init', '--bare', '-q', str(remote))
        git('init', '-q')
        for key, value in [('user.name', 'Fixture'), ('user.email', 'fixture@example.test'), ('commit.gpgsign', 'false')]:
            git('config', key, value)
        (self.project / 'pnpm-lock.yaml').write_text('before')
        git('add', '.')
        git('commit', '-qm', 'ancestor')
        ancestor = git('rev-parse', 'HEAD')
        git('commit', '--allow-empty', '-qm', 'event head')
        source = git('rev-parse', 'HEAD')
        git('commit', '--allow-empty', '-qm', 'newer head')
        newer = git('rev-parse', 'HEAD')
        git('remote', 'add', 'origin', str(remote))
        imported = self.root / 'imported'
        imported.mkdir()
        (imported / 'lockfile').write_text('after')
        ref = 'refs/heads/release-please--main'
        for target in [ancestor, newer, None, source]:
            with self.subTest(remote_head=target):
                git('reset', '--hard', source)
                if target is None:
                    git('--git-dir', str(remote), 'update-ref', '-d', ref)
                else:
                    git('push', '-q', '--force', 'origin', target + ':' + ref)
                Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
                result = self.run_step('pnpm-lockfile-sync.yml', 'push', HEAD_REF='release-please--main', COMMIT_MESSAGE='sync', LOCKFILE='pnpm-lock.yaml', PUSH_TOKEN='fixture-secret', WORKING_DIR='.', IMPORT_DIR=str(imported))
                self.okay(result)
                actual = git('ls-remote', 'origin', ref).split()
                if target == source:
                    self.assertEqual(source, git('rev-parse', 'HEAD^'))
                    self.assertEqual('after', git('--git-dir', str(remote), 'show', ref + ':pnpm-lock.yaml'))
                else:
                    self.assertEqual([target, ref] if target else [], actual)
                    self.assertIn('status=superseded', Path(self.env['GITHUB_OUTPUT']).read_text())

    def test_lockfile_publication_does_not_hide_push_or_remote_read_failures(self):
        real_git = shutil.which('git')
        def git(*args):
            return subprocess.check_output([real_git, *args], cwd=self.project, text=True, stderr=subprocess.STDOUT).strip()
        remote = self.root / 'denied-remote.git'
        git('init', '--bare', '-q', str(remote))
        git('init', '-q')
        for key, value in [('user.name', 'Fixture'), ('user.email', 'fixture@example.test'), ('commit.gpgsign', 'false')]: git('config', key, value)
        (self.project / 'pnpm-lock.yaml').write_text('before')
        git('add', '.')
        git('commit', '-qm', 'event head')
        source = git('rev-parse', 'HEAD')
        git('remote', 'add', 'origin', str(remote))
        git('push', '-q', 'origin', 'HEAD:refs/heads/release-please--main')
        imported = self.root / 'imported'
        imported.mkdir()
        (imported / 'lockfile').write_text('after')
        self.stub('git', 'import os, sys\na=sys.argv[1:]\nif "push" in a or ("ls-remote" in a and os.environ["FAIL_READ"] == "true"): sys.exit(1)\nos.execv(' + repr(real_git) + ', [' + repr(real_git) + '] + a)\n')
        for fail_read in ['false', 'true']:
            git('reset', '--hard', source)
            Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
            result = self.run_step('pnpm-lockfile-sync.yml', 'push', HEAD_REF='release-please--main', COMMIT_MESSAGE='sync', LOCKFILE='pnpm-lock.yaml', PUSH_TOKEN='fixture-secret', WORKING_DIR='.', IMPORT_DIR=str(imported), FAIL_READ=fail_read)
            self.assertNotEqual(0, result.returncode)
            self.assertFalse(Path(self.env['GITHUB_OUTPUT']).exists())
            self.assertEqual(source, git('ls-remote', 'origin', 'refs/heads/release-please--main').split()[0])

    def test_lockfile_handoff_exports_only_changed_regular_bytes(self):
        import hashlib
        path = self.project / 'pnpm-lock.yaml'
        path.write_text('before')
        original = hashlib.sha256(path.read_bytes()).hexdigest()
        self.okay(self.run_step('pnpm-lockfile-sync.yml', 'snapshot', LOCKFILE=path.name))
        self.assertIn('sha256=' + original, Path(self.env['GITHUB_OUTPUT']).read_text())
        self.okay(self.run_step('pnpm-lockfile-sync.yml', 'export', LOCKFILE=path.name, ORIGINAL_SHA=original))
        self.assertIn('changed=false', Path(self.env['GITHUB_OUTPUT']).read_text())
        Path(self.env['GITHUB_OUTPUT']).unlink()
        path.write_text('after')
        self.okay(self.run_step('pnpm-lockfile-sync.yml', 'export', LOCKFILE=path.name, ORIGINAL_SHA=original))
        output = Path(self.env['GITHUB_OUTPUT']).read_text()
        self.assertIn('changed=true', output)
        exported = Path(re.search(r'path=(.*)', output)[1])
        self.assertEqual('after', exported.read_text())
        self.assertEqual(['lockfile'], [p.name for p in exported.parent.iterdir()])
        path.unlink()
        path.symlink_to(self.project / 'package.json')
        (self.project / 'package.json').write_text('{}')
        self.assertNotEqual(0, self.run_step('pnpm-lockfile-sync.yml', 'export', LOCKFILE=path.name, ORIGINAL_SHA=original).returncode)

    def test_lockfile_handoff_uses_actual_scripts_in_separate_workspaces(self):
        script = ROOT / 'scripts/check_pnpm.py'
        self.okay(subprocess.run([sys.executable, '-B', str(script), 'export', '--directory', str(self.root / 'generation')], env=self.env, text=True, capture_output=True, timeout=45))
        output = Path(self.env['GITHUB_OUTPUT']).read_text()
        exported = Path(re.search(r'path=(.*)', output)[1])
        imported = self.root / 'downloaded'
        imported.mkdir()
        shutil.copyfile(exported, imported / 'lockfile')
        self.okay(subprocess.run([sys.executable, '-B', str(script), 'publish', '--directory', str(self.root / 'publication'), '--import-directory', str(imported)], env=self.env, text=True, capture_output=True, timeout=45))

    def test_lockfile_publication_rejects_escape_metadata_and_symlinks(self):
        imported = self.root / 'imported'
        imported.mkdir()
        source = imported / 'lockfile'
        target = self.project / 'pnpm-lock.yaml'
        args = dict(HEAD_REF='release-please--main', COMMIT_MESSAGE='sync', LOCKFILE=target.name, PUSH_TOKEN='fixture-secret', IMPORT_DIR=str(imported))
        for directory, target_link, source_link, message in [('..', False, False, 'not in the subpath'), ('.git', False, False, 'must not select Git metadata'), ('.', True, False, 'Publication target must be'), ('.', False, True, 'Imported artifact must contain')]:
            target.unlink(missing_ok=True)
            source.unlink(missing_ok=True)
            (self.project / 'original').write_text('before')
            (imported / 'original').write_text('after')
            target.symlink_to(self.project / 'original') if target_link else target.write_text('before')
            source.symlink_to(imported / 'original') if source_link else source.write_text('after')
            result = self.run_step('pnpm-lockfile-sync.yml', 'push', **args, WORKING_DIR=directory)
            self.assertNotEqual(0, result.returncode)
            self.assertIn(message, result.stderr)
            self.assertEqual('before', (self.project / 'original').read_text())

    def test_neovim_installers_fail_early_on_unprovisioned_runners(self):
        for name, identity in [('nvim-format.yml', 'Install stylua'), ('nvim-lint.yml', 'Install luacheck'), ('nvim-tests.yml', 'Install Neovim')]:
            result = subprocess.run(['/bin/bash', '-eo', 'pipefail', '-c', step(name, identity)['run']], cwd=self.project, env={**self.env, 'PATH': str(self.bin)}, text=True, capture_output=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('Runner prerequisite missing: gh', result.stdout)

    def test_homebrew_optional_credentials_skip_before_asset_download(self):
        queue = workflow('homebrew-formula.yml')['jobs']['update-formula']['concurrency']
        self.assertEqual('max', queue['queue'])
        self.assertFalse(queue['cancel-in-progress'])
        self.okay(self.run_step('homebrew-formula.yml', 'auth', HAS_TOKEN='false', REQUIRED='false'))
        self.assertIn('status=skipped', Path(self.env['GITHUB_OUTPUT']).read_text())
        steps = workflow('homebrew-formula.yml')['jobs']['update-formula']['steps']
        ids = [item.get('id') for item in steps]
        self.assertLess(ids.index('auth'), ids.index('formula'))
        self.assertEqual("${{ steps.auth.outputs.status == 'ready' }}", step('homebrew-formula.yml', 'formula')['if'])
        self.assertNotEqual(0, self.run_step('homebrew-formula.yml', 'auth', HAS_TOKEN='false', REQUIRED='true').returncode)
        output = workflow('homebrew-formula.yml')['jobs']['update-formula']['outputs']['status']
        for auth, published, expected in [('skipped', '', 'skipped'), ('ready', '', 'failed'), ('', '', 'failed'), ('ready', 'published', 'published'), ('ready', 'unchanged', 'unchanged')]:
            context = SimpleNamespace(auth=SimpleNamespace(outputs=SimpleNamespace(status=auth)), publish=SimpleNamespace(outputs=SimpleNamespace(status=published)))
            self.assertEqual(expected, expression(output, steps_context=context))

    def test_fork_pull_requests_never_restore_dependency_or_build_caches(self):
        for name in ['ci.yml', 'go-ci.yml', 'go-lint.yml', 'go-security.yml', 'go-goreleaser.yml']:
            for item in (item for job in workflow(name)['jobs'].values() for item in job['steps']):
                if not item.get('name', '').startswith(('Restore dependencies', 'Restore Go module cache', 'Restore Go build cache', 'Restore golangci-lint cache')):
                    continue
                for event, ref, source, allowed in [('push', 'refs/heads/main', '', True), ('workflow_dispatch', 'refs/heads/feature', 'owner/project', True), ('pull_request', 'refs/pull/1/merge', 'owner/project', True), ('pull_request', 'refs/pull/1/merge', 'fork/project', False), ('pull_request_target', 'refs/heads/main', 'fork/project', False)]:
                    with self.subTest(workflow=name, step=item['name'], event=event, ref=ref, source=source):
                        result = expression(item.get('if', '${{ true }}'), event=event, ref=ref, source=source, cache=True)
                        # Cache path existence is independent of the source-authority guard.
                        self.assertEqual(str(allowed), result)
                        self.assertEqual('False', expression(item['if'], event=event, ref=ref, source=source, cache=False))
                self.assertTrue(workflow(name)['on']['workflow_call']['inputs']['cache']['default'])
            for job in workflow(name)['jobs'].values():
                for item in job['steps']:
                    if item.get('uses', '').startswith('actions/cache/save@'):
                        self.assertIn('inputs.cache && inputs.save-cache', item['if'])
        for name, identity, setting, disabled in [('ci.yml', 'Install mise', 'cache', 'False')]:
            self.assertEqual(disabled, expression(step(name, identity)['with'][setting], event='pull_request', source='fork/project', cache=True))
            self.assertEqual(disabled, expression(step(name, identity)['with'][setting], cache=False))

    def test_equivalent_release_targets_and_acl_actions_share_the_correct_queues(self):
        release = workflow('release-please.yml')['jobs']['release-please']['concurrency']['group']
        self.assertEqual(expression(release, **{'target-branch': ''}), expression(release, **{'target-branch': 'main'}))
        self.assertEqual('max', workflow('release-please.yml')['jobs']['release-please']['concurrency'].get('queue'))
        acl = workflow('tailscale-acl.yml')['jobs']['acl']['concurrency']['group']
        auto_apply = expression(acl, action='', tailnet='example')
        explicit_apply = expression(acl, action='apply', tailnet='example')
        pr_test = expression(acl, event='pull_request', ref='refs/pull/1/merge', action='', tailnet='example')
        explicit_test = expression(acl, action='test', tailnet='example')
        self.assertEqual(auto_apply, explicit_apply)
        self.assertEqual(auto_apply, expression(acl, action='apply', tailnet='-'))
        self.assertEqual(pr_test, explicit_test)
        self.assertNotEqual(auto_apply, pr_test)
        self.assertNotEqual(pr_test, expression(acl, event='pull_request', action='', tailnet='example', run_id=2))
        self.assertEqual(auto_apply, expression(acl, action='apply', tailnet='example', run_id=2))
        self.assertEqual('max', workflow('tailscale-acl.yml')['jobs']['acl']['concurrency']['queue'])
        environment = workflow('tailscale-acl.yml')['jobs']['acl']['environment']
        for event, ref, action, protected in [('push', 'refs/heads/main', '', 'production'), ('workflow_dispatch', 'refs/heads/main', 'apply', 'production'), ('pull_request', 'refs/pull/1/merge', '', ''), ('push', 'refs/heads/main', 'test', '')]:
            self.assertEqual(protected, expression(environment, event=event, ref=ref, action=action, environment='production'))

    def test_lockfile_sync_rejects_directories_and_commits_only_the_lockfile(self):
        for lockfile in ['.', '..', 'dir/name', '']:
            self.assertNotEqual(0, self.run_step('pnpm-lockfile-sync.yml', 'Validate sync inputs', PREFIX='release-please--', LOCKFILE=lockfile).returncode)
            self.assertNotEqual(0, self.run_step('pnpm-lockfile-sync.yml', 'push', HEAD_REF='release-please--main', COMMIT_MESSAGE='sync', LOCKFILE=lockfile, PUSH_TOKEN='').returncode)
        (self.project / 'directory').mkdir()
        self.assertNotEqual(0, self.run_step('pnpm-lockfile-sync.yml', 'push', HEAD_REF='release-please--main', COMMIT_MESSAGE='sync', LOCKFILE='directory', PUSH_TOKEN='').returncode)
        remote = self.root / 'lockfile-remote.git'
        subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
        (self.project / 'pnpm-lock.yaml').write_text('before')
        (self.project / 'unrelated.txt').write_text('before')
        for command in [['init', '-q'], ['config', 'user.name', 'Test'], ['config', 'user.email', 'test@example.test'], ['config', 'commit.gpgsign', 'false'], ['add', '.'], ['commit', '-qm', 'initial'], ['remote', 'add', 'origin', str(remote)]]:
            subprocess.run(['git'] + command, cwd=self.project, check=True)
        subprocess.run(['git', 'push', '-q', 'origin', 'HEAD:refs/heads/release-please--main'], cwd=self.project, check=True)
        (self.project / 'pnpm-lock.yaml').write_text('after')
        (self.project / 'unrelated.txt').write_text('after')
        imported = self.root / 'lockfile-import'
        imported.mkdir()
        (imported / 'lockfile').write_text('after')
        args = dict(HEAD_REF='release-please--main', COMMIT_MESSAGE='sync', LOCKFILE='pnpm-lock.yaml', PUSH_TOKEN='', WORKING_DIR='.', IMPORT_DIR=str(imported))
        self.okay(self.run_step('pnpm-lockfile-sync.yml', 'push', **args))
        changed = subprocess.check_output(['git', 'diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD'], cwd=self.project, text=True)
        self.assertEqual('pnpm-lock.yaml\n', changed)
        self.okay(self.run_step('pnpm-lockfile-sync.yml', 'push', **args))
        self.assertIn('status=unchanged', Path(self.env['GITHUB_OUTPUT']).read_text())

    def test_major_tag_remote_reads_are_authenticated_and_share_one_snapshot(self):
        self.stub('git', '''import json, os, pathlib, sys
args = sys.argv[1:]
log = pathlib.Path(os.environ['RUNNER_TEMP']) / 'git-calls.jsonl'
with log.open('a') as out: out.write(json.dumps(args) + '\\n')
if 'rev-list' in args: print('a' * 40)
if 'ls-remote' in args:
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    count = sum('ls-remote' in call for call in calls)
    if count == 1:
        print('c' * 40 + '\\trefs/tags/v1')
        print('b' * 40 + '\\trefs/tags/v1^{}')
    else: print('a' * 40 + '\\trefs/tags/v1')
''')
        self.okay(self.run_step('repository-release-please.yml', 'move', TAG_NAME='v1.2.3', TESTED_SHA='a' * 40, PUSH_TOKEN='fake-token', HAS_TAG_TOKEN='true'))
        calls = [json.loads(line) for line in (self.root / 'git-calls.jsonl').read_text().splitlines()]
        remote_calls = [call for call in calls if any(command in call for command in ['fetch', 'ls-remote', 'push'])]
        for call in remote_calls:
            self.assertIn('credential.helper=', call)
            self.assertTrue(any(arg.startswith('credential.helper=!') for arg in call))
        self.assertEqual(2, sum('ls-remote' in call for call in calls))
        push = next(call for call in calls if 'push' in call)
        self.assertIn('--force-with-lease=refs/tags/v1:' + 'c' * 40, push)

    def test_tailscale_explicit_apply_cannot_bypass_default_branch_guard(self):
        (self.project / 'policy.hujson').write_text('{}')
        env = dict(REQUESTED='apply', EVENT_NAME='pull_request', REF='refs/pull/1/merge', DEFAULT_BRANCH='main', POLICY_FILE='policy.hujson')
        self.assertNotEqual(0, self.run_step('tailscale-acl.yml', 'resolve', **env).returncode)
        self.okay(self.run_step('tailscale-acl.yml', 'resolve', **dict(env, EVENT_NAME='push', REF='refs/heads/main')))

    def test_tailscale_skips_fork_authentication(self):
        guard = workflow('tailscale-acl.yml')['jobs']['acl']['if']
        for event, source, allowed in [('pull_request', 'fork/project', False), ('pull_request_target', 'fork/project', False), ('pull_request', 'owner/project', True), ('push', 'owner/project', True), ('workflow_dispatch', 'owner/project', True)]:
            self.assertEqual(str(allowed), expression(guard, event=event, source=source))

    def test_tailscale_checks_proposed_policy_on_same_repository_pr_target(self):
        checkout = step('tailscale-acl.yml', 'Checkout')['with']
        self.assertIn('ref', checkout)
        for event, expected in [('pull_request_target', 'b' * 40), ('pull_request', 'a' * 40), ('push', 'a' * 40), ('workflow_dispatch', 'a' * 40)]:
            self.assertEqual(expected, expression(checkout['ref'], event=event))
        guard = workflow('tailscale-acl.yml')['jobs']['acl']['if']
        self.assertEqual('False', expression(guard, event='pull_request_target', source='fork/project'))
        self.assertEqual('True', expression(guard, event='pull_request_target', source='owner/project'))

    def test_tailscale_policy_stays_inside_checkout(self):
        env = dict(REQUESTED='test', EVENT_NAME='push', REF='refs/heads/main', DEFAULT_BRANCH='main')
        policies = self.project / 'policies'
        policies.mkdir()
        policy = policies / 'tailnet.hujson'
        policy.write_text('{}')
        (self.project / 'policy-link.hujson').symlink_to(policy)
        for name in ['policies/tailnet.hujson', 'policies/../policies/tailnet.hujson', 'policy-link.hujson']:
            self.okay(self.run_step('tailscale-acl.yml', 'resolve', POLICY_FILE=name, **env))
        with tempfile.TemporaryDirectory() as outside:
            host_policy = Path(outside) / 'host.hujson'
            host_policy.write_text('{}')
            (self.project / 'escape.hujson').symlink_to(host_policy)
            for name in [str(policy), str(host_policy), os.path.relpath(host_policy, self.project), 'escape.hujson']:
                with self.subTest(policy=name):
                    Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
                    result = self.run_step('tailscale-acl.yml', 'resolve', POLICY_FILE=name, **env)
                    self.assertNotEqual(0, result.returncode)
                    self.assertFalse(Path(self.env['GITHUB_OUTPUT']).exists())

    def test_major_tag_push_failure_and_remote_mismatch_fail(self):
        checkout = step('repository-release-please.yml', 'Checkout')['with']
        self.assertEqual('${{ secrets.RELEASE_TAG_TOKEN || github.token }}', checkout['token'])
        self.assertFalse(checkout['persist-credentials'])
        self.stub('git', '''import os, sys
args = sys.argv[1:]
if 'rev-list' in args: print('a' * 40)
if 'ls-remote' in args: print('b' * 40 + '\\trefs/tags/v1')
if 'push' in args and os.environ['FAIL_PUSH'] == 'true': sys.exit(1)
''')
        for failed_push in ['true', 'false']:
            Path(self.env['GITHUB_OUTPUT']).unlink(missing_ok=True)
            result = self.run_step('repository-release-please.yml', 'move', TAG_NAME='v1.2.3', TESTED_SHA='a' * 40, PUSH_TOKEN='fake-token', HAS_TAG_TOKEN='true', FAIL_PUSH=failed_push)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('Push failed' if failed_push == 'true' else 'Remote major tag does not point', result.stdout + result.stderr)
            self.assertFalse(Path(self.env['GITHUB_OUTPUT']).exists())

    def test_no_broad_install_or_implicit_browser_setup_in_library(self):
        mise = step('ci.yml', 'Install mise')['with']
        self.assertEqual('${{ inputs.install-tools }}', mise['install_args'])
        for path in workflow_files():
            self.assertNotIn('apt-get', path.read_text())
        self.assertNotIn('playwright install', (ROOT / 'mise.toml').read_text())

    def test_major_tag_publication_handles_annotated_refs_and_rejects_wrong_sha(self):
        remote = self.root / 'remote.git'
        subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
        commands = [
            ['init', '-q'], ['config', 'user.name', 'Test'], ['config', 'user.email', 'test@example.test'],
            ['config', 'commit.gpgsign', 'false'], ['config', 'tag.gpgsign', 'false'],
            ['commit', '--allow-empty', '-qm', 'one'], ['tag', 'v1.0.0'], ['tag', '-a', 'v1', '-m', 'old major'],
            ['commit', '--allow-empty', '-qm', 'two'], ['tag', 'v1.1.0'], ['remote', 'add', 'origin', str(remote)], ['push', '-q', '--tags', 'origin'],
        ]
        for command in commands:
            subprocess.run(['git'] + command, cwd=self.project, check=True)
        sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.project, text=True).strip()
        env = dict(TAG_NAME='v1.1.0', TESTED_SHA='0' * 40, PUSH_TOKEN='', HAS_TAG_TOKEN='true')
        self.assertNotEqual(0, self.run_step('repository-release-please.yml', 'move', **env).returncode)
        env['TESTED_SHA'] = sha
        self.okay(self.run_step('repository-release-please.yml', 'move', **env))
        self.okay(self.run_step('repository-release-please.yml', 'move', **env))
        published = subprocess.check_output(['git', '--git-dir', str(remote), 'rev-parse', 'refs/tags/v1'], text=True).strip()
        self.assertEqual(sha, published)
        old_sha = subprocess.check_output(['git', 'rev-parse', 'v1.0.0'], cwd=self.project, text=True).strip()
        self.assertNotEqual(0, self.run_step('repository-release-please.yml', 'move', **dict(env, TAG_NAME='v1.0.0', TESTED_SHA=old_sha)).returncode)

    def test_major_tag_rejects_leading_zero_versions_before_remote_mutation(self):
        marker = self.root / 'git-invoked'
        self.stub('git', f'import pathlib\npathlib.Path({str(marker)!r}).touch()\n')
        for tag in ['v01.2.3', 'v1.02.3', 'v1.2.03']:
            with self.subTest(tag=tag):
                marker.unlink(missing_ok=True)
                result = self.run_step('repository-release-please.yml', 'move', TAG_NAME=tag, TESTED_SHA='a' * 40, PUSH_TOKEN='', HAS_TAG_TOKEN='true')
                self.assertNotEqual(0, result.returncode)
                self.assertFalse(marker.exists())


class Policy(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('checks', ROOT / 'scripts/check.py')
        self.checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.checks)

    def test_checkout_credential_policy_matches_case_insensitive_action_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for action in ['actions/checkout', 'Actions/Checkout', 'ACTIONS/CHECKOUT']:
                for persist in [None, True, False]:
                    document = {'on': 'push', 'jobs': {'run': {'runs-on': 'ubuntu-latest', 'timeout-minutes': 5, 'permissions': {'contents': 'read'}, 'steps': [{'uses': action + '@' + 'a' * 40}]}}}
                    if persist is not None:
                        document['jobs']['run']['steps'][0]['with'] = {'persist-credentials': persist}
                    (root / 'test.yml').write_text(yaml.safe_dump(document))
                    self.assertEqual(persist is False, not self.checks.validate(root), (action, persist))

    def test_generated_reference_covers_both_workflow_extensions(self):
        spec = importlib.util.spec_from_file_location('reference', ROOT / 'scripts/reference.py')
        reference = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reference)
        with tempfile.TemporaryDirectory() as directory:
            reference.ROOT = Path(directory)
            workflows = reference.ROOT / '.github/workflows'
            workflows.mkdir(parents=True)
            for extension in ['yml', 'yaml']:
                (workflows / ('fixture.' + extension)).write_text('name: Fixture\n"on": {workflow_call: {inputs: {sample: {type: string, description: Original}}}}\njobs: {}\n')
            first = reference.render()
            for extension in ['yml', 'yaml']:
                self.assertIn('## fixture.' + extension, first)
            path = workflows / 'fixture.yaml'
            path.write_text(path.read_text().replace('Original', 'Changed'))
            self.assertNotEqual(first, reference.render())

    def test_policy_accepts_explicit_empty_permissions_but_rejects_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = {'on': 'push', 'jobs': {'run': {'runs-on': 'ubuntu-latest', 'timeout-minutes': 5, 'steps': [{'run': 'echo okay'}]}}}
            for scope in ['workflow', 'job', 'missing']:
                document = json.loads(json.dumps(base))
                if scope == 'workflow': document['permissions'] = {}
                if scope == 'job': document['jobs']['run']['permissions'] = {}
                (root / 'test.yml').write_text(yaml.safe_dump(document))
                self.assertEqual(scope == 'missing', bool(self.checks.validate(root)), scope)

    def test_reference_renders_permission_scalars_and_empty_mappings(self):
        spec = importlib.util.spec_from_file_location('reference', ROOT / 'scripts/reference.py')
        reference = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reference)
        with tempfile.TemporaryDirectory() as directory:
            reference.ROOT = Path(directory)
            workflows = reference.ROOT / '.github/workflows'
            workflows.mkdir(parents=True)
            for permissions, rendered in [('read-all', '`read-all`'), ('write-all', '`write-all`'), ({}, '`{}`')]:
                (workflows / 'fixture.yml').write_text(yaml.safe_dump({'name': 'Fixture', 'on': {'workflow_call': {}}, 'jobs': {'run': {'permissions': permissions}}}))
                self.assertIn(rendered, reference.render())

    def test_reference_normalizes_all_line_endings_and_escapes_table_pipes(self):
        spec = importlib.util.spec_from_file_location('reference', ROOT / 'scripts/reference.py')
        reference = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reference)
        self.assertEqual('one<br>two<br>three<br>four\\|five', reference.cell('one\r\ntwo\rthree\nfour|five'))

    def test_reference_supports_scalar_and_list_reusable_triggers(self):
        spec = importlib.util.spec_from_file_location('reference', ROOT / 'scripts/reference.py')
        reference = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reference)
        with tempfile.TemporaryDirectory() as directory:
            reference.ROOT = Path(directory)
            workflows = reference.ROOT / '.github/workflows'
            workflows.mkdir(parents=True)
            for trigger in ['workflow_call', ['workflow_call'], ['push', 'workflow_call'], {'workflow_call': {}}]:
                with self.subTest(trigger=trigger):
                    (workflows / 'fixture.yml').write_text(yaml.safe_dump({'name': 'Shorthand', 'on': trigger, 'jobs': {'run': {'permissions': {'contents': 'read'}}}}))
                    self.assertIn('Shorthand.', reference.render())
                    self.assertIn('`contents: read`', reference.render())

    def test_reference_handles_unnamed_workflows_and_distinguishes_inherited_permissions(self):
        spec = importlib.util.spec_from_file_location('reference', ROOT / 'scripts/reference.py')
        reference = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reference)
        with tempfile.TemporaryDirectory() as directory:
            reference.ROOT = Path(directory)
            workflows = reference.ROOT / '.github/workflows'
            workflows.mkdir(parents=True)
            path = workflows / 'unnamed.yaml'
            base = {'on': {'workflow_call': {}}, 'jobs': {'run': {'runs-on': 'ubuntu-latest'}}}
            path.write_text(yaml.safe_dump(base))
            rendered = reference.render()
            self.assertIn('unnamed.yaml.', rendered)
            self.assertIn('inherited from the caller', rendered)
            self.assertNotIn('no token permissions', rendered)
            for scope in ['workflow', 'job']:
                fixture = dict(base, jobs={'run': dict(base['jobs']['run'])})
                target = fixture if scope == 'workflow' else fixture['jobs']['run']
                for permissions, expected in [({}, 'no token permissions'), ({'contents': 'read'}, '`contents: read`')]:
                    target['permissions'] = permissions
                    path.write_text(yaml.safe_dump(fixture))
                    self.assertIn(expected, reference.render())

    def test_policy_rejects_empty_duplicate_yaml_and_unpinned_job_or_docker_uses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertTrue(self.checks.validate(root))
            file = root / 'test.yaml'
            for text in ['', 'name: one\nname: two\n', 'on: push\njobs:\n  test:\n    uses: owner/repo/.github/workflows/test.yml@v1\n', 'on: push\njobs:\n  test:\n    timeout-minutes: 5\n    permissions: {contents: read}\n    steps:\n      - uses: docker://image:latest\n']:
                file.write_text(text)
                self.assertTrue(self.checks.validate(root), text)

    def test_local_calls_reject_missing_permission_and_missing_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            callee = root / 'callee.yml'
            callee.write_text('on: {workflow_call: {}}\njobs:\n  run:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    permissions: {contents: read, packages: read}\n    steps: [{run: echo okay}]\n')
            caller = root / 'caller.yml'
            text = 'on: push\npermissions: {contents: read}\njobs:\n  run:\n    uses: ./.github/workflows/callee.yml\n'
            caller.write_text(text)
            self.assertTrue(self.checks.validate(root))
            caller.write_text(text.replace('contents: read}', 'contents: read, packages: read}'))
            self.assertEqual([], self.checks.validate(root))
            for shorthand in ['read-all', 'write-all']:
                caller.write_text(text.replace('{contents: read}', shorthand))
                self.assertTrue(any('scoped permission mappings' in error for error in self.checks.validate(root)))
            callee.unlink()
            self.assertTrue(self.checks.validate(root))
            (root / 'leaf.yml').write_text('on: {workflow_call: {}}\njobs:\n  run:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    permissions: {packages: write}\n    steps: [{run: echo okay}]\n')
            callee.write_text('on: {workflow_call: {}}\npermissions: {contents: read}\njobs:\n  run:\n    uses: ./.github/workflows/leaf.yml\n')
            caller.write_text(text.replace('contents: read}', 'contents: read, packages: write}'))
            self.assertTrue(any('callee.yml' in error and 'caller must grant packages' in error for error in self.checks.validate(root)))

    def test_local_workflow_calls_reject_noncanonical_paths_including_nested_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            leaf = {'on': {'workflow_call': {}}, 'jobs': {'run': {'runs-on': 'ubuntu-latest', 'timeout-minutes': 5, 'permissions': {'contents': 'read'}, 'steps': [{'run': 'echo okay'}]}}}
            (root / 'leaf.yml').write_text(yaml.safe_dump(leaf))
            caller = {'on': 'push', 'permissions': {'contents': 'read'}, 'jobs': {'run': {'uses': './.github/workflows/leaf.yml'}}}
            path = root / 'caller.yml'
            path.write_text(yaml.safe_dump(caller))
            self.assertEqual([], self.checks.validate(root))
            invalid = ['./.github/workflows/../leaf.yml', './elsewhere/leaf.yml', './.github/workflows/nested/leaf.yml', '$/.github/workflows/leaf.yml', './.github/workflows//leaf.yml']
            for use in invalid:
                caller['jobs']['run']['uses'] = use
                path.write_text(yaml.safe_dump(caller))
                self.assertTrue(self.checks.validate(root), use)
                with self.assertRaises(ValueError):
                    self.checks.call_permissions(path)
            caller['jobs']['run']['uses'] = './.github/workflows/linked.yml'
            path.write_text(yaml.safe_dump(caller))
            with tempfile.TemporaryDirectory() as outside:
                target = Path(outside) / 'leaf.yml'
                target.write_text(yaml.safe_dump(leaf))
                (root / 'linked.yml').symlink_to(target)
                self.assertTrue(self.checks.validate(root))

    def test_registration_and_release_gate_cover_all_checks_and_merge_queue(self):
        tests = workflow('contract-tests.yml')
        self.assertIn('merge_group', tests['on'])
        self.assertNotIn('paths', tests['on']['pull_request'] or {})
        required = set(tests['jobs']['checks']['needs'])
        self.assertEqual(set(tests['jobs']) - {'checks'}, required)
        runs = [step.get('run', '') for step in tests['jobs']['validate']['steps']]
        self.assertTrue(any('scripts/check.py' in run for run in runs))
        self.assertTrue(any('scripts/check_nvim.py --prepare' in run for run in runs))
        self.assertEqual('max', tests['jobs']['queue-proof']['concurrency']['queue'])
        self.assertEqual(3, len(tests['jobs']['queue-proof']['strategy']['matrix']['item']))
        bootstrap = step('contract-tests.yml', 'Install actionlint')
        self.assertTrue(bootstrap['uses'].startswith('jdx/mise-action@'))
        assert_nonempty_pin(self, bootstrap['with']['version'], MISE_RELEASE, 'contract-tests mise-action version')
        release = workflow('repository-release-please.yml')
        self.assertEqual('validate', release['jobs']['release']['needs'])
        run = step('repository-release-please.yml', 'move')['run']
        self.assertIn('test "$target_sha" = "$TESTED_SHA"', run)
        self.assertIn('test "$published_sha" = "$target_sha"', run)
        self.assertIn('--force-with-lease', run)

    def test_reusable_call_schema_and_literal_input_types(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'callee.yml').write_text('on: {workflow_call: {inputs: {environment: {type: string, required: true}, snapshot: {type: boolean}}}}\njobs:\n  run:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    permissions: {contents: read}\n    steps: [{run: echo okay}]\n')
            base = {'on': 'push', 'permissions': {'contents': 'read'}, 'jobs': {'run': {'uses': './.github/workflows/callee.yml', 'with': {'environment': 'release', 'snapshot': True}}}}
            caller = root / 'caller.yml'
            caller.write_text(yaml.safe_dump(base))
            self.assertEqual([], self.checks.validate(root))
            supported = dict(base, jobs={'run': dict(base['jobs']['run'], **{'cache-mode': 'read'})})
            caller.write_text(yaml.safe_dump(supported))
            self.assertEqual([], self.checks.validate(root))
            for extra in [{'environment': 'release'}, {'runs-on': 'ubuntu-latest'}, {'with': {'snapshot': True}}, {'with': {'environment': 'release', 'snapshot': 'true'}}, {'with': {'environment': 'release', 'unknown': True}}]:
                invalid = dict(base, jobs={'run': dict(base['jobs']['run'], **extra)})
                caller.write_text(yaml.safe_dump(invalid))
                self.assertTrue(self.checks.validate(root), extra)
        release = workflow('repository-release-please.yml')['jobs']['release']
        self.assertNotIn('environment', release)
        self.assertEqual('release', release['with']['environment'])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = 'on: push\njobs:\n  first: &defaults\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    permissions: {contents: read}\n    steps: [{run: echo okay}]\n  second: *defaults\n'
            path = root / 'anchors.yml'
            path.write_text(source)
            self.assertEqual([], self.checks.validate(root))
            path.write_text(source.replace('second: *defaults', 'second:\n    <<: *defaults'))
            self.assertTrue(any('YAML merge keys' in error for error in self.checks.validate(root)))
            for where in ['workflow', 'job']:
                for queue, cancel, accepted in [('max', False, True), ('single', True, True), ('max', True, False), ('invalid', False, False)]:
                    document = yaml.safe_load(source)
                    document['on'] = document.pop(True)
                    target = document if where == 'workflow' else document['jobs']['first']
                    target['concurrency'] = {'group': 'fixture', 'queue': queue, 'cancel-in-progress': cancel}
                    path.write_text(yaml.safe_dump(document))
                    self.assertEqual(accepted, not self.checks.validate(root), (where, queue, cancel))
                    if accepted:
                        result = subprocess.run(['actionlint', '-ignore', self.checks.QUEUE_COMPAT, str(path)], capture_output=True, text=True)
                        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
