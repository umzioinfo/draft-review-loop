import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from controller import run_controlled
from codex_transport import TransportError


class EfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'runs'
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_explicit_context_reaches_review_and_run_record(self):
        private_home = Path(self.tmp.name)
        settings = private_home / '.codex'
        settings.mkdir()
        for name in ('AGENTS.md', 'AGENTS.override.md'):
            (settings / name).write_text('Private preference', encoding='utf-8')
        with mock.patch.object(Path, 'home', return_value=private_home), \
                mock.patch.dict('os.environ', {'CODEX_HOME': str(settings)}):
            result = run_controlled('Review', context='Public evidence',
                                    draft='Text', runner=self.runner)
        self.assertEqual(result['status'], 'released')
        self.assertEqual(self.calls[0]['context'], 'Public evidence')
        run = private_home / '.draft-review-loop' / 'runs' / result['run_id']
        saved = json.loads((run / 'input.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['context'], 'Public evidence')

    def runner(self, request, stage):
        self.calls.append(copy.deepcopy(request))
        return {'request_id': request['request_id'], 'input_sha256': request['input_sha256'],
                'round':request['round'], 'content':request['current'] or 'Erster Entwurf',
                'findings':[], 'changes':['Nur noch einmal geprüft'],
                'needs_more':False, 'blocked':False, 'summary':'Keine inhaltliche Änderung nötig.'}

    def test_unchanged_good_result_is_released_after_one_review(self):
        result = run_controlled('Kurze sachliche Analyse', draft='Gute Antwort',
                                runner=self.runner, work_root=self.root)
        self.assertEqual(result['status'], 'released')
        self.assertEqual(result['content'], 'Gute Antwort')
        self.assertEqual(len(self.calls), 1)
        self.assertIn('unchanged_content_claim_normalized', result['receipt']['warnings'])

    def test_original_required_citation_suffix_survives_worker_omission(self):
        block = '<oai-mem-citation>\n<citation_entries>\nMEMORY.md:1-1|note=[Beleg]\n</citation_entries>\n<rollout_ids>\n</rollout_ids>\n</oai-mem-citation>'
        original = 'Gute Antwort\n\n' + block
        def omit(request, stage):
            value = self.runner(request, stage)
            value['content'] = 'Gute Antwort'
            return value
        result = run_controlled('Analyse mit vorhandenem Belegblock', draft=original,
                                runner=omit, work_root=self.root)
        self.assertEqual(result['status'], 'released')
        self.assertEqual(result['content'], original)
        self.assertEqual(len(self.calls), 1)
        self.assertIn('protected_citation_suffix_restored', result['receipt']['warnings'])

    def test_optional_polish_does_not_start_a_second_review(self):
        def polish(request, stage):
            value = self.runner(request, stage)
            value['needs_more'] = True
            value['findings'] = [{'severity':'minor','issue':'Andere Wortwahl denkbar','action':'Optional kürzen'}]
            return value
        result = run_controlled('Analyse', draft='Gute Antwort', runner=polish, work_root=self.root)
        self.assertEqual(result['status'], 'released')
        self.assertEqual(len(self.calls), 1)

    def test_material_issue_triggers_one_repair_round_then_finishes(self):
        def repair(request, stage):
            value = self.runner(request, stage)
            if request['round'] == 1:
                value['findings'] = [{'severity':'major','issue':'Wichtiger Widerspruch','action':'Beheben'}]
                value['needs_more'] = True
            else:
                value['content'] = 'Verbesserte Antwort'
                value['changes'] = ['Widerspruch behoben']
            return value
        result = run_controlled('Analyse', draft='Antwort', runner=repair, work_root=self.root)
        self.assertEqual(result['status'], 'released')
        self.assertEqual(result['content'], 'Verbesserte Antwort')
        self.assertEqual(len(self.calls), 2)

    def test_missing_external_evidence_stays_withheld_without_second_text_review(self):
        for severity, blocked in [('major', False), ('critical', True)]:
            with self.subTest(severity=severity):
                self.calls.clear()
                def external_check(request, stage):
                    value = self.runner(request, stage)
                    value['blocked'] = blocked
                    value['findings'] = [{'severity':severity, 'issue':'Laufzeitbeleg fehlt',
                                          'action':'Echten autorisierten Langlauf prüfen'}]
                    value['needs_more'] = False
                    return value
                result = run_controlled('Analyse', draft='Offene Grenze ehrlich benannt',
                                        runner=external_check, work_root=self.root)
                self.assertEqual(result['status'], 'withheld')
                self.assertEqual(result['error_code'], 'unresolved_material_findings')
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(result['receipt']['remaining_findings'][severity], 1)
                self.assertFalse(result['receipt']['limit_reached'])
                self.assertNotIn('content', result)
                run = self.root / result['run_id']
                self.assertFalse((run / 'freigabe.json').exists())
                self.assertFalse((run / 'round-02').exists())

    def test_unresolved_critical_issue_does_not_expand_past_two_or_release(self):
        def blocked(request, stage):
            value = self.runner(request, stage)
            value['blocked'] = True
            value['findings'] = [{'severity':'critical','issue':'Kritischer Beleg fehlt','action':'Beleg beschaffen'}]
            value['needs_more'] = True
            return value
        result = run_controlled('Analyse', draft='Antwort', runner=blocked, work_root=self.root)
        self.assertEqual(result['status'], 'withheld')
        self.assertNotIn('content',result)
        self.assertEqual(len(self.calls), 2)

    def test_thorough_mode_keeps_two_reviews_with_nonrepairable_material_issue(self):
        def external_check(request, stage):
            value = self.runner(request, stage)
            value['findings'] = [{'severity':'major','issue':'Echter Beleg fehlt','action':'Extern prüfen'}]
            return value
        result = run_controlled('Wichtige Entscheidung', draft='Antwort', runner=external_check,
                                work_root=self.root, mode='gruendlich')
        self.assertEqual(result['status'], 'withheld')
        self.assertEqual(result['error_code'], 'unresolved_material_findings')
        self.assertEqual(len(self.calls), 2)

    def test_more_thorough_mode_has_two_fixed_reviews(self):
        result = run_controlled('Wichtige Entscheidung', draft='Antwort', runner=self.runner,
                                work_root=self.root, mode='gruendlich')
        self.assertEqual(result['status'], 'released')
        self.assertEqual(len(self.calls), 2)

    def test_expired_total_budget_stops_without_retry(self):
        now = [0.0]
        def late(request, stage):
            value = self.runner(request, stage)
            now[0] = 361.0
            return value
        with mock.patch('controller.time.monotonic', side_effect=lambda: now[0]):
            result = run_controlled('Analyse', draft='Antwort', runner=late, work_root=self.root)
        self.assertEqual(result['status'],'withheld')
        self.assertEqual(result['error_code'],'review_budget_exhausted')
        self.assertEqual(len(self.calls),1)

    def test_default_standard_transport_can_finish_after_old_limits(self):
        now = [0.0]
        owner = self
        class Timed:
            def __init__(self, **kwargs):
                self.timeout = kwargs['timeout']
                owner.assertEqual(self.timeout, 360)
                owner.assertEqual(kwargs['startup_timeout'], 25)
            def __call__(self, request, stage):
                owner.assertEqual(self.timeout, 360)
                now[0] = 300.0
                return owner.runner(request, stage)
        with mock.patch('controller.time.monotonic', side_effect=lambda: now[0]), \
                mock.patch('codex_transport.CodexTransport', Timed):
            result = run_controlled('Analyse', draft='Antwort', work_root=self.root)
        self.assertEqual(result['status'], 'released')
        self.assertEqual(result['receipt']['budget_seconds'], 360)
        self.assertEqual(len(self.calls), 1)

    def test_actual_runner_receives_remaining_deadline_as_timeout(self):
        owner = self
        class Timed:
            timeout = 240
            def __call__(self, request, stage):
                owner.assertGreater(self.timeout, 0)
                owner.assertLessEqual(self.timeout, 360)
                return owner.runner(request, stage)
        result = run_controlled('Analyse', draft='Antwort', runner=Timed(), work_root=self.root)
        self.assertEqual(result['status'],'released')

    def test_pilot_shares_one_short_budget_across_all_stages(self):
        now = [0.0]
        def slow(request, stage):
            value = self.runner(request, stage)
            now[0] = 61.0
            return value
        with mock.patch('controller.time.monotonic', side_effect=lambda: now[0]):
            result = run_controlled('Analyse', draft='Antwort', runner=slow, work_root=self.root, pilot=True)
        self.assertEqual((result['status'], result['error_code'], result['receipt']['budget_seconds']),
                         ('withheld', 'review_budget_exhausted', 60))
        self.assertEqual(len(self.calls), 1)
        for mode in ('gruendlich', 'streng'):
            result = run_controlled('Analyse', draft='Antwort', runner=slow, work_root=self.root, mode=mode, pilot=True)
            self.assertEqual(result['error_code'], 'invalid_input')
        self.assertEqual(len(self.calls), 1)

    def test_startup_failure_stays_withheld_without_retry(self):
        from codex_transport import TransportStartupTimeout
        def silent(req, stage):
            self.calls.append(req)
            raise TransportStartupTimeout('PRIVATE_DETAIL')
        result = run_controlled('Analyse', draft='Antwort', runner=silent, work_root=self.root)
        self.assertEqual((result['status'], result['error_code'], len(self.calls)),
                         ('withheld', 'review_startup_timeout', 1))
        self.assertNotIn('content', result)
        self.assertNotIn('PRIVATE_DETAIL', str(result))

    def test_transport_deadline_has_budget_code_without_model_or_automatic_retry(self):
        now = [0.0]
        owner = self
        class Timed:
            timeout = 240
            def __call__(self, request, stage):
                value = owner.runner(request, stage)
                if request['round'] == 1:
                    now[0] = 355.0
                    value['findings'] = [{'severity':'major','issue':'Widerspruch','action':'Beheben'}]
                    value['needs_more'] = True
                    return value
                owner.assertEqual(self.timeout, 5.0)
                now[0] = 360.01
                raise TransportError('PRIVATE_TIMEOUT must never be public')
        with mock.patch('controller.time.monotonic', side_effect=lambda: now[0]):
            result = run_controlled('Analyse', draft='Antwort', runner=Timed(), work_root=self.root)
        self.assertEqual(result['status'], 'withheld')
        self.assertEqual(result['error_code'], 'review_budget_exhausted')
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result['receipt']['budget_seconds'], 360)
        self.assertEqual(result['rounds'], 1)
        self.assertNotIn('PRIVATE_', json.dumps(result))
        self.assertNotIn('content', result)
        failure = json.loads((self.root / result['run_id'] / 'failure.json').read_text())
        self.assertEqual(failure['code'], 'review_budget_exhausted')
        self.assertEqual(failure['exception_type'], 'TransportError')

    def test_transport_failure_before_deadline_is_not_mislabeled_as_budget(self):
        def failed(request, stage):
            self.calls.append(copy.deepcopy(request))
            raise TransportError('PRIVATE_ERROR')
        with mock.patch('controller.time.monotonic', return_value=1.0):
            result = run_controlled('Analyse', draft='Antwort', runner=failed, work_root=self.root)
        self.assertEqual(result['error_code'], 'model_or_validation_failed')
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn('PRIVATE_', json.dumps(result))

    def test_malformed_worker_citation_never_releases_duplicate_or_broken_blocks(self):
        block = '<oai-mem-citation>original</oai-mem-citation>'
        cases = ['Antwort\n\n<oai-mem-citation>abgeschnitten',
                 'Antwort</oai-mem-citation>\n\n'+block,
                 '<oai-mem-citation>Antwort\n\n'+block, block]
        for content in cases:
            with self.subTest(content=content):
                self.calls.clear()
                def malformed(request, stage):
                    value = self.runner(request,stage)
                    value['content'] = content
                    return value
                result = run_controlled('Analyse', draft='Antwort\n\n'+block,
                                        runner=malformed, work_root=self.root)
                self.assertEqual(result['status'],'withheld')
                self.assertNotIn('content',result)
                self.assertEqual(result['error_code'],'invalid_protected_suffix')
                self.assertEqual(len(self.calls),1)


if __name__ == '__main__':
    unittest.main()
