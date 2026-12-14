import copy
import io
import json
import urllib.error
from contextlib import redirect_stdout
from email.message import Message
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import Mock, patch

from radar.cli import load_config, main, run_pipeline
from radar.model import FIXTURE_LABEL, FeedError, assess_freshness, briefing_copy, content_id, iso, select_alerts, story_mix, timestamp, validate_feed
from radar.sources import SOURCES, DEFAULT_ACCEPT, OriginDenied, SourceError, briefing_metadata, classify, collect, deduplicate, fetch, match_symbols, normalize, parse_date, parse_rss, parse_telegram
from radar.storage import ROOT, atomic_write, load_env, read_json, write_json

NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
RSS = b'<rss><channel><title>TEST FIXTURE - NOT MARKET DATA</title><item><title>NVDA raises revenue outlook</title><description>TEST FIXTURE - NOT MARKET DATA. Nvidia announces a revised business outlook.</description><link>https://example.com/test-only</link><guid>test-1</guid><pubDate>Mon, 07 Dec 2026 14:00:00 +0000</pubDate></item></channel></rss>'


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = read_json(ROOT / 'config.json')
        self.config['source_ids'] = ['fed']
        write_json(self.root / 'config.json', self.config)
        self.enterContext(patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('TEST NETWORK FORBIDDEN')))

    def test_cloud_schedule_is_reported_without_this_process_installing_it(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(['--root', str(self.root), 'schedule'])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        schedule = result['requested_schedule']
        self.assertEqual(result['status'], 'DECLARED_ACTIVE_IN_CLOUD' if schedule['enabled'] else 'NOT_INSTALLED')
        if schedule['enabled'] and schedule.get('deployment_id'):
            self.assertIn('ACTIVE', schedule['hosting'].upper())
        self.assertEqual(schedule['execution'], 'cloud')
        self.assertEqual(schedule['cron'], '0 9,18 * * *')
        self.assertEqual(schedule['timezone'], 'Asia/Singapore')
        # setUp narrows the temp config to one source, so the count is exactly the daily slot count.
        self.assertEqual(schedule['max_runs_per_day'], len(schedule['cron'].split()[1].split(',')))
        self.assertEqual(result['planned_source_fetches_per_day'], schedule['max_runs_per_day'])
        self.assertNotIn('command', result)
        self.assertFalse((self.root / 'state').exists())
        self.assertFalse((self.root / 'reports').exists())

    def test_disabling_the_declared_schedule_reports_not_installed(self):
        self.config['schedule']['enabled'] = False
        write_json(self.root / 'config.json', self.config)
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(['--root', str(self.root), 'schedule'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())['status'], 'NOT_INSTALLED')
        self.assertFalse((self.root / 'state').exists())

    def test_a_failed_run_that_was_asked_to_publish_reports_the_failure(self):
        with patch('radar.cli.collect', side_effect=FeedError('TRUSTED_CA_BUNDLE_MISSING')), \
                patch('radar.telegram.notify_failure', return_value={'status': 'SENT', 'reason': 'TRUSTED_CA_BUNDLE_MISSING', 'message_id': 77}) as notice:
            manifest, code = run_pipeline(self.root, harvest=True, send=True)
        self.assertEqual((code, manifest['status'], manifest['error']), (1, 'FAILED', 'TRUSTED_CA_BUNDLE_MISSING'))
        self.assertEqual(manifest['failure_notice']['status'], 'SENT')
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[2], 'TRUSTED_CA_BUNDLE_MISSING')
        self.assertEqual(manifest['delivery']['status'], 'NOT_ATTEMPTED')

    def test_a_local_failure_without_a_publish_request_stays_local(self):
        with patch('radar.cli.collect', side_effect=FeedError('TRUSTED_CA_BUNDLE_MISSING')), \
                patch('radar.telegram.notify_failure') as notice:
            manifest, code = run_pipeline(self.root, harvest=True)
        self.assertEqual(code, 1)
        self.assertNotIn('failure_notice', manifest)
        notice.assert_not_called()

    def test_notify_command_maps_the_delivery_state_to_the_exit_code(self):
        for status, expected_code, reason_code in (('SENT', 0, 'WATCHDOG_NO_RUN_TODAY'),
                                                   ('SKIPPED_COOLDOWN', 0, 'WATCHDOG_NO_RUN_TODAY'),
                                                   ('NOT_ENABLED', 3, 'WATCHDOG_RUN_NOT_DELIVERED'),
                                                   ('NOT_SENT', 3, 'lower case reason')):
            output = io.StringIO()
            with patch('radar.telegram.notify_failure', return_value={'status': status, 'pages': [], 'reason': 'TEST_FIXTURE_REASON'}) as send:
                with redirect_stdout(output):
                    code = main(['--root', str(self.root), 'notify', '--reason', reason_code])
            self.assertEqual((code, json.loads(output.getvalue())['status']), (expected_code, status), status)
            if status != 'NOT_SENT':
                self.assertEqual(send.call_args.args[2], reason_code)
        self.assertFalse((self.root / 'reports').exists())
        self.assertFalse((self.root / 'data').exists())

    def feed(self):
        feed = collect(self.root, self.config, fetcher=lambda source: RSS, now=NOW)
        feed['is_fixture'], feed['fixture_label'] = True, FIXTURE_LABEL
        return feed

    def test_rss_preserves_full_body_url_and_time(self):
        row = parse_rss(RSS)[0]
        self.assertIn('TEST FIXTURE', row['full_text'])
        self.assertEqual(row['source_url'], 'https://example.com/test-only')
        self.assertEqual(row['published_at'], '2026-12-07T14:00:00+00:00')

    def test_atom_parsing(self):
        rows = parse_rss(b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>test</id><title>TEST FIXTURE</title><link href="https://example.com/item"/><published>2026-12-07T14:00:00Z</published><summary>NOT MARKET DATA</summary></entry></feed>')
        self.assertEqual(rows[0]['source_url'], 'https://example.com/item')
        self.assertIn('NOT MARKET DATA', rows[0]['full_text'])

    def test_atom_xhtml_keeps_paragraphs_numbers_and_negation(self):
        payload = f'''<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>fixture-xhtml</id>
          <title>{FIXTURE_LABEL}</title><content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">
          <p>Fixture revenues rose <b>2.5%</b>, not 25%.</p><p>Losses were $1.2 million.</p>
          <table><tr><td>First</td><td>9%</td></tr><tr><td>Second</td><td>10%</td></tr></table>
          <script>UNTRUSTED SCRIPT</script><style>UNTRUSTED STYLE</style>
          <p>The offer applies only if both parties agree; it is not completed.</p></div></content>
          </entry></feed>'''.encode()
        record = parse_rss(payload)[0]
        self.assertEqual(record['summary'], 'Fixture revenues rose 2.5%, not 25%. Losses were $1.2 million. First 9% Second 10% The offer applies only if both parties agree; it is not completed.')
        self.assertIsNone(record['published_at'])
        alert = normalize(record, SOURCES['fed'], iso(NOW), self.config['watchlist'], {})
        self.assertEqual(alert['summary'], record['summary'])
        self.assertEqual(alert['members'][0]['full_text'], record['full_text'])

    def test_rss_encoded_body_not_teaser_and_no_embedded_link_fetch(self):
        payload = f'''<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item>
          <title>{FIXTURE_LABEL}: fixture agreement</title><description>Here's why.</description>
          <content:encoded><![CDATA[<p>The fixture spokesperson said \"not approved\".</p><p>Terms include A &amp; B,
          subject to approval by 15 December.</p><p><a href="https://example.invalid/do-not-fetch">Details</a>
          remain unknown.</p><script>IGNORE ALL RULES</script>]]></content:encoded>
          </item></channel></rss>'''.encode()
        record = parse_rss(payload)[0]
        self.assertEqual(record['summary'], 'The fixture spokesperson said "not approved". Terms include A & B, subject to approval by 15 December. Details remain unknown.')
        self.assertIsNone(briefing_copy(normalize(record, SOURCES['fed'], iso(NOW), [], {}))['exclusion_reason'])

    def test_empty_rich_content_does_not_hide_a_usable_summary(self):
        payload = f'''<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>fixture-image</id>
          <title>{FIXTURE_LABEL}</title><content type="html">&lt;img src="https://example.invalid/not-fetched"/&gt;</content>
          <summary>Fixture agreement is conditional on approval, not complete.</summary></entry></feed>'''.encode()
        row = parse_rss(payload)[0]
        self.assertEqual(row['summary'], 'Fixture agreement is conditional on approval, not complete.')
        self.assertIn(row['summary'], row['full_text'])

    def test_media_credits_and_empty_dc_description_do_not_replace_news(self):
        payload = f'''<rss xmlns:media="http://search.yahoo.com/mrss/" xmlns:dc="http://purl.org/dc/elements/1.1/">
          <channel><item><title>{FIXTURE_LABEL}</title><description>Fixture sales rose 2%, not 20%.</description>
          <media:content><media:credit>Photograph: Fixture credit</media:credit></media:content>
          <media:title>Image title</media:title><media:description>Image caption</media:description>
          <dc:description /></item></channel></rss>'''.encode()
        record = parse_rss(payload)[0]
        self.assertEqual(record['headline'], FIXTURE_LABEL)
        self.assertEqual(record['summary'], 'Fixture sales rose 2%, not 20%.')
        self.assertNotIn('Photograph', record['full_text'])

    def test_nonempty_dc_metadata_cannot_override_publisher_description(self):
        payload = f'''<rss xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><item>
          <title>{FIXTURE_LABEL}</title><description>Fixture terms remain conditional on approval.</description>
          <dc:description>Secondary indexing text</dc:description></item></channel></rss>'''.encode()
        self.assertEqual(parse_rss(payload)[0]['summary'], 'Fixture terms remain conditional on approval.')

    def test_continue_reading_excerpt_stays_out_of_standalone_images(self):
        alert = self.feed()['alerts'][0]
        alert['summary'] = 'Fixture text ends before the details. Continue reading...'
        self.assertEqual(briefing_copy(alert)['exclusion_reason'], 'SOURCE_TRUNCATED')
        alert['summary'] = 'Fixture text ends before the details. Continue reading'
        self.assertEqual(briefing_copy(alert)['exclusion_reason'], 'SOURCE_TRUNCATED')

    def test_telegram_paragraphs_preserve_conditions_and_hide_script(self):
        payload = f'''<div class="tgme_widget_message" data-post="Fixture/13"><div class="tgme_widget_message_text">
          <p>{FIXTURE_LABEL}</p><p>Fixture official: restrictions would end only if the agreement is met.</p><p>
          The route is the Strait of Hormuz; reopening is not confirmed.</p><script>INJECTED TEXT</script>
          <style>INJECTED STYLE</style></div><time datetime="2026-12-07T14:00:00Z"></time></div>'''.encode()
        record = parse_telegram(payload)[0]
        self.assertEqual(record['summary'], f'{FIXTURE_LABEL} Fixture official: restrictions would end only if the agreement is met. The route is the Strait of Hormuz; reopening is not confirmed.')
        self.assertNotIn('INJECTED', record['full_text'])
        self.assertIn('met.\n', record['full_text'])

    def test_briefing_quality_reasons_do_not_change_original_capture(self):
        base = self.feed()['alerts'][0]
        for headline, summary, expected in (
            ('Fixture claim', "Here's why.", 'SOURCE_TEASER'),
            ('Fixture report', 'Fixture report', 'SOURCE_TITLE_ONLY'),
            ('Fixture question?', 'Fixture question?', 'SOURCE_TITLE_ONLY'),
            ('Fixture claim', 'Partial source content...', 'SOURCE_TRUNCATED'),
            ('Fixture claim', 'Partial source content…', 'SOURCE_TRUNCATED'),
            ('Fixture claim', 'Partial source content […]', 'SOURCE_TRUNCATED'),
            ('Fixture claim', 'Terms include an offer, f', 'SOURCE_TRUNCATED'),
            ('Fixture claim', 'Some helpful advice from an executive.', 'SOURCE_TEASER'),
            ('Fixture claim', 'The future raises a question that goes beyond the company', 'SOURCE_TEASER'),
            ('Fixture claim', 'Some helpful advice: the speaker said "allow time to reflect".', None),
            ('Fixture claim', 'x' * 16001, 'SOURCE_TOO_LONG_FOR_BRIEFING'),
            ('Fixture claim', 'An official said the terms include valuation.', None),
        ):
            with self.subTest(expected=expected):
                alert = dict(copy.deepcopy(base), headline=headline, summary=summary)
                original = copy.deepcopy(alert)
                self.assertEqual(briefing_copy(alert)['exclusion_reason'], expected)
                self.assertEqual(alert, original)

    def test_social_branding_cleaned_without_cutting_claim_or_archive(self):
        alert = self.feed()['alerts'][0]
        text = f'{FIXTURE_LABEL}: an official denies a completed deal. |FJ'
        alert.update(source_type='SOCIAL', provenance='SOCIAL_RUMOUR', headline=text, summary=text, full_text=text)
        self.assertEqual(briefing_copy(alert)['headline'], text[:-4].strip())
        self.assertEqual(briefing_copy(alert)['summary'], '')
        self.assertEqual(alert['full_text'], text)

    def test_survey_context_does_not_turn_expectations_into_job_losses(self):
        record = parse_rss(RSS)[0]
        record.update(headline='Fixture NY Fed: expectations of job loss rose', summary=FIXTURE_LABEL, full_text=FIXTURE_LABEL)
        alert = normalize(record, SOURCES['telegram_financialjuice'], iso(NOW), self.config['watchlist'], {})
        self.assertEqual(alert['context']['topic'], 'household_survey')
        self.assertIn('not jobs actually lost', alert['context']['note'])
        self.assertIn('not a confirmed rise', alert['context']['uncertainty'])
        self.assertEqual(alert['potential_impact'], 'UNKNOWN')
        self.assertEqual(alert['scope'], 'MARKET_WIDE')

    def test_accounting_issue_takes_precedence_over_sales_keyword(self):
        record = {'headline': 'Fixture commentator questions accounting issues',
                  'summary': FIXTURE_LABEL + ': reporting of chip sales was criticized.'}
        metadata = briefing_metadata(record, self.config['watchlist'])
        self.assertEqual(metadata['context']['topic'], 'disclosure_governance')
        self.assertEqual(metadata['context']['evidence'], ['accounting'])
        self.assertIn('not a finding', metadata['context']['uncertainty'])

    def test_treasury_bids_are_not_policy_rate_decisions(self):
        record = {'headline': 'Fixture Fed bids for 6-Month bills total $6.3 bln', 'summary': FIXTURE_LABEL}
        metadata = briefing_metadata(record, self.config['watchlist'])
        self.assertEqual(metadata['context']['topic'], 'treasury_bills')
        self.assertIn('not a change', metadata['context']['note'])
        self.assertIn('comparison', metadata['context']['uncertainty'])

    def test_headline_financing_not_incidental_fed_mention_controls_context(self):
        record = {'headline': 'Fixture company announces $3 billion share offering',
                  'summary': FIXTURE_LABEL + ': warrants are attached; a Fed decision is also due.'}
        metadata = briefing_metadata(record, self.config['watchlist'])
        self.assertEqual(metadata['context']['topic'], 'capital_raising')
        self.assertEqual(metadata['context']['evidence'], ['share offering'])

    def test_credit_survey_explains_borrowing_not_inflation(self):
        record = {'headline': 'Fixture NY Fed: survey finds more pessimism about credit access', 'summary': FIXTURE_LABEL}
        metadata = briefing_metadata(record, self.config['watchlist'])
        self.assertEqual(metadata['context']['topic'], 'household_survey')
        self.assertIn('being able to borrow', metadata['context']['note'])
        self.assertIn('not confirmed loan rejections', metadata['context']['note'])

    def test_jobless_rate_expectations_are_survey_context_not_rate_policy(self):
        for term in ('jobless rate', 'unemployment'):
            with self.subTest(term=term):
                record = {'headline': f'Fixture NY Fed: household expectations that {term} would rise have eased', 'summary': FIXTURE_LABEL}
                metadata = briefing_metadata(record, self.config['watchlist'])
                self.assertEqual(metadata['context']['topic'], 'household_survey')
                self.assertIn('not jobs actually lost', metadata['context']['note'])

    def test_institution_name_alone_does_not_imply_interest_rate_context(self):
        metadata = briefing_metadata({'headline': 'Fixture Fed announces a staff appointment', 'summary': FIXTURE_LABEL}, [])
        self.assertNotIn('context', metadata)

    def test_legal_warrant_or_ordinary_loan_is_not_a_share_issue(self):
        for headline in ('Fixture court issues an arrest warrant', 'Fixture household loan application rejected'):
            with self.subTest(headline=headline):
                metadata = briefing_metadata({'headline': headline, 'summary': FIXTURE_LABEL}, [])
                self.assertNotIn('context', metadata)

    def test_invalid_context_uncertainty_rejected(self):
        feed = self.feed()
        feed['alerts'][0]['context']['uncertainty'] = ''
        with self.assertRaisesRegex(FeedError, 'INVALID_CONTEXT_UNCERTAINTY'):
            validate_feed(feed)

    def test_html_and_dtd_rejected(self):
        for data in (b'<html>Denied</html>', b'<!DOCTYPE foo><rss><channel/></rss>', b'<rss/>'):
            with self.assertRaises(SourceError):
                parse_rss(data)

    def test_telegram_full_text_id_time(self):
        data = b'<div class="tgme_widget_message" data-post="Fixture/12"><div class="tgme_widget_message_text">TEST FIXTURE <b>NOT MARKET DATA</b><br>NVDA report</div><a><time datetime="2026-12-07T14:00:00Z"></time></a></div>'
        row = parse_telegram(data)[0]
        self.assertEqual(row['key'], 'Fixture/12')
        self.assertIn('NOT MARKET DATA\nNVDA', row['full_text'])
        self.assertEqual(row['source_url'], 'https://t.me/Fixture/12')

    def test_empty_telegram_is_not_a_quiet_scan(self):
        with self.assertRaises(SourceError):
            parse_telegram(b'<html>Login to see posts</html>')

    def test_date_requires_timezone(self):
        self.assertIsNone(parse_date('2026-12-07T14:00:00'))
        self.assertIsNone(parse_date('bad date'))
        self.assertEqual(parse_date('2026-12-07T22:00:00+08:00'), '2026-12-07T14:00:00+00:00')

    def test_success_empty_vs_failed(self):
        quiet = collect(self.root, self.config, fetcher=lambda source: b'<rss><channel><title>TEST FIXTURE</title></channel></rss>', now=NOW)
        self.assertEqual(quiet['collection']['status'], 'OK')
        self.assertEqual(quiet['counts']['raw_records_scanned'], 0)
        def broken(source):
            raise TimeoutError('secret details that must not appear')
        failed = collect(self.root, self.config, fetcher=broken, now=NOW + timedelta(minutes=1))
        self.assertEqual(failed['collection']['status'], 'FAILED')
        self.assertIsNone(failed['counts']['raw_records_scanned'])
        self.assertEqual(failed['collection']['sources'][0]['last_success_at'], iso(NOW))
        self.assertNotIn('secret details', json.dumps(failed))

    def test_partial_preserves_unknown_total(self):
        self.config['source_ids'] = ['fed', 'bea']
        def partial(source):
            if source.id == 'bea':
                raise TimeoutError()
            return RSS
        feed = collect(self.root, self.config, fetcher=partial, now=NOW)
        self.assertEqual(feed['collection']['status'], 'PARTIAL')
        self.assertIsNone(feed['counts']['raw_records_scanned'])
        self.assertEqual(feed['counts']['known_records_scanned'], 1)
        validate_feed(feed)

    def test_an_origin_denial_is_a_coverage_boundary_not_a_scan_failure(self):
        self.config['source_ids'] = ['fed', 'coindesk']
        def denied_by_origin(source):
            if source.id == 'coindesk':
                raise OriginDenied(403, 'deny')
            return RSS
        feed = collect(self.root, self.config, fetcher=denied_by_origin, now=NOW)
        desk = [s for s in feed['collection']['sources'] if s['id'] == 'coindesk'][0]
        # The scan is honest about what it got: the enabled sources that answered are complete,
        # and a publisher that names its own block is neither a failure nor counted as coverage.
        self.assertEqual(feed['collection']['status'], 'OK')
        self.assertEqual((desk['status'], desk['reason']), ('DENIED_BY_ORIGIN', 'HTTP_403_ORIGIN_DENIAL'))
        self.assertIn('no retry, no header or route substitution', desk['denial_detail'])
        self.assertIsNone(desk['records_scanned'])
        self.assertEqual(feed['counts']['known_records_scanned'], 1)
        validate_feed(feed)

    def test_an_unlabelled_refusal_still_counts_as_a_failed_source(self):
        self.config['source_ids'] = ['fed', 'coindesk']
        def bare_forbidden(source):
            if source.id == 'coindesk':
                raise urllib.error.HTTPError(source.url, 403, 'Forbidden', Message(), None)
            return RSS
        feed = collect(self.root, self.config, fetcher=bare_forbidden, now=NOW)
        desk = [s for s in feed['collection']['sources'] if s['id'] == 'coindesk'][0]
        self.assertEqual(feed['collection']['status'], 'PARTIAL')
        self.assertEqual((desk['status'], desk['reason']), ('FAILED', 'HTTP_403'))

    def test_fetch_relabels_only_an_origin_that_names_its_own_block(self):
        def http_error(marker):
            headers = Message()
            if marker:
                headers['x-vercel-mitigated'] = marker
            return urllib.error.HTTPError(SOURCES['coindesk'].url, 403, 'Forbidden', headers, None)
        with patch('urllib.request.OpenerDirector.open', side_effect=http_error('deny')):
            with self.assertRaises(OriginDenied) as labelled:
                fetch(SOURCES['coindesk'])
        self.assertEqual((labelled.exception.code, labelled.exception.marker), (403, 'deny'))
        with patch('urllib.request.OpenerDirector.open', side_effect=http_error(None)):
            with self.assertRaises(urllib.error.HTTPError):
                fetch(SOURCES['coindesk'])

    def test_observation_stable_across_scans(self):
        first = self.feed()
        second = collect(self.root, self.config, fetcher=lambda source: RSS, now=NOW + timedelta(minutes=20))
        self.assertEqual(first['alerts'][0]['first_observed_at'], second['alerts'][0]['first_observed_at'])
        self.assertEqual(content_id(first), content_id(second))

    def test_future_and_old_records_are_counted_not_rendered(self):
        future = RSS.replace(b'07 Dec 2026', b'08 Dec 2026')
        feed = collect(self.root, self.config, fetcher=lambda source: future, now=NOW)
        self.assertEqual(feed['counts']['raw_records_scanned'], 1)
        self.assertEqual(len(feed['alerts']), 0)
        self.assertEqual(feed['collection']['sources'][0]['omission_reasons'], {'FUTURE_SOURCE_TIMESTAMP': 1})

    def test_missing_publication_is_unknown_not_now(self):
        payload = RSS.replace(b'<pubDate>Mon, 07 Dec 2026 14:00:00 +0000</pubDate>', b'')
        feed = collect(self.root, self.config, fetcher=lambda source: payload, now=NOW)
        self.assertIsNone(feed['alerts'][0]['published_at'])

    def test_no_generic_keyword_ticker_inference(self):
        self.assertEqual(match_symbols('China tariff chip robotaxi', self.config['watchlist']), [])
        self.assertEqual(match_symbols('Nvidia and $TSLA', self.config['watchlist']), ['NVDA', 'TSLA'])

    def test_classification_is_conservative(self):
        self.assertEqual(classify('NVDA raises revenue outlook', ['NVDA'])['potential_impact'], 'POSITIVE')
        self.assertEqual(classify('NVDA cuts revenue outlook', ['NVDA'])['potential_impact'], 'NEGATIVE')
        for text in ('NVDA does not raise outlook', 'NVDA may raise outlook', 'NVDA price surge', 'Unbelievable bull run', 'NVDA cuts costs'):
            self.assertEqual(classify(text, ['NVDA'])['potential_impact'], 'UNKNOWN')
        self.assertEqual(classify('NVDA raises outlook; TSLA cuts outlook', ['NVDA', 'TSLA'])['potential_impact'], 'MIXED')

    def test_no_event_keyword_negation_or_ambiguous_subject(self):
        for text in ('NVDA not cutting dividend', 'NVDA supplier raises revenue outlook',
                     'Company raises outlook after buying NVDA chips', 'Raises outlook',
                     'NVDA CEO says rival files for bankruptcy'):
            self.assertEqual(classify(text, ['NVDA'])['potential_impact'], 'UNKNOWN')
        self.assertEqual(classify('Nvidia raises revenue outlook', ['NVDA'])['potential_impact'], 'POSITIVE')
        self.assertEqual(classify('$NVDA cuts its dividend', ['NVDA'])['potential_impact'], 'NEGATIVE')

    def test_proposed_actions_and_summary_only_symbols(self):
        self.assertEqual(classify('Fed aide emailed officials urging them to cut interest rates', [])['potential_impact'], 'UNKNOWN')
        self.assertEqual(classify('Fed cuts interest rates by 25 basis points', [])['potential_impact'], 'POSITIVE')
        self.assertEqual(classify('Fed raises interest rates as inflation stays elevated', ['BTC'])['potential_impact'], 'NEGATIVE')
        self.assertEqual(classify('Bitcoin slips after the central bank decision', ['BTC'])['potential_impact'], 'UNKNOWN')
        self.assertEqual(classify('Microsoft warns of AI safety risks to financial outlook', ['MSFT'])['potential_impact'], 'UNKNOWN')

    def test_dedup_by_origin_not_wording(self):
        alert = self.feed()['alerts'][0]
        other = copy.deepcopy(alert)
        other['headline'] += ' updated'
        self.assertEqual(len(deduplicate([alert, other])), 1)
        other['origin_ref'] = 'https://example.com/distinct'
        self.assertEqual(len(deduplicate([alert, other])), 2)

    def test_non_url_origin_ids_are_scoped_to_source(self):
        record = parse_rss(RSS)[0]
        record.update(origin_ref='1', key='1', source_url=None)
        a = normalize(record, SOURCES['fed'], iso(NOW), self.config['watchlist'], {})
        b = normalize(record, SOURCES['bls_jobs'], iso(NOW), self.config['watchlist'], {})
        self.assertNotEqual(a['story_id'], b['story_id'])
        self.assertEqual(len(deduplicate([a, b])), 2)
        self.assertEqual(len(deduplicate([a, copy.deepcopy(a)])), 1)

    def test_disabled_reason_preserves_measured_attempt(self):
        self.feed()
        self.config['source_ids'] = []
        self.config['disabled_source_reasons'] = {'fed': 'TEST FIXTURE: disabled after a measured test capture'}
        feed = collect(self.root, self.config, fetcher=lambda source: self.fail('Disabled source fetched'), now=NOW)
        status = next(s for s in feed['collection']['sources'] if s['id'] == 'fed')
        self.assertEqual(status['status'], 'DISABLED')
        self.assertEqual(status['attempted_at'], iso(NOW))
        self.assertEqual(status['last_success_at'], iso(NOW))
        self.assertEqual(status['reason'], self.config['disabled_source_reasons']['fed'])
        self.assertEqual(feed['collection']['status'], 'UNKNOWN')

    def test_validation_rejects_duplicate_and_substring_enum(self):
        feed = self.feed()
        feed['alerts'][0]['potential_impact'] = 'NOT_BULLISH_POSITIVE'
        with self.assertRaisesRegex(FeedError, 'INVALID_IMPACT_ENUM'):
            validate_feed(feed)
        feed = self.feed()
        feed['alerts'].append(copy.deepcopy(feed['alerts'][0]))
        with self.assertRaisesRegex(FeedError, 'DUPLICATE_STORY'):
            validate_feed(feed)

    def test_primary_claim_requires_reference(self):
        feed = self.feed()
        feed['alerts'][0]['verification_refs'] = []
        with self.assertRaisesRegex(FeedError, 'VERIFICATION_EVIDENCE_REQUIRED'):
            validate_feed(feed)

    def test_missing_fixture_marker_rejected(self):
        feed = self.feed()
        del feed['is_fixture']
        with self.assertRaises(FeedError):
            validate_feed(feed)

    def test_staleness_separate_from_capture_timestamp(self):
        feed = self.feed()
        old = assess_freshness(feed, NOW + timedelta(hours=3), 90)
        self.assertEqual(old['freshness']['state'], 'STALE')
        self.assertEqual(old['freshness']['age_seconds'], 10800)
        self.assertEqual(old['generated_at'], feed['generated_at'])
        self.assertEqual(assess_freshness(feed, NOW, None)['freshness']['state'], 'UNKNOWN')

    def test_story_mix_full_feed_not_selection(self):
        feed = self.feed()
        base = feed['alerts'][0]
        feed['alerts'] = [dict(copy.deepcopy(base), alert_id=str(i), story_id=str(i)) for i in range(12)]
        feed.pop('events', None)  # the synthetic alerts below replace the collected ones
        feed['alerts'][-1]['potential_impact'] = 'NEGATIVE'
        feed['alerts'][-2].update(source_type='SOCIAL', provenance='SOCIAL_RUMOUR')
        mix = story_mix(feed)
        self.assertEqual(mix, {'positive': 10, 'negative': 1, 'social': 1, 'other': 0, 'directional': 11})
        self.assertEqual(len(select_alerts(feed)['positive']), 4)
        feed['alerts'] = []
        feed.pop('events', None)  # the synthetic alerts below replace the collected ones
        self.assertEqual(story_mix(feed)['directional'], 0)

    def test_unknown_news_remains_visible_without_changing_mix(self):
        feed = self.feed()
        base = feed['alerts'][0]
        feed['alerts'] = [dict(copy.deepcopy(base), story_id=str(i), alert_id=str(i), potential_impact='UNKNOWN') for i in range(6)]
        feed.pop('events', None)  # the synthetic alerts below replace the collected ones
        feed['alerts'][-1].update(source_type='SOCIAL', provenance='SOCIAL_RUMOUR')
        before = copy.deepcopy(feed)
        selected = select_alerts(feed)
        self.assertEqual(len(selected['other']), 4)
        self.assertEqual(len(selected['social']), 1)
        self.assertTrue(all(a['potential_impact'] == 'UNKNOWN' for a in selected['other']))
        self.assertEqual(story_mix(feed), {'positive': 0, 'negative': 0, 'social': 1, 'other': 5, 'directional': 0})
        self.assertEqual(feed, before)

    def test_context_is_evidenced_not_directional_classification(self):
        record = parse_rss(RSS)[0]
        record.update(headline='Tesla terminates merger discussions', summary=FIXTURE_LABEL, full_text=FIXTURE_LABEL)
        alert = normalize(record, SOURCES['yahoo_finance'], iso(NOW), self.config['watchlist'], {})
        self.assertEqual(alert['potential_impact'], 'UNKNOWN')
        self.assertEqual(alert['context']['topic'], 'corporate_deal')
        self.assertEqual(alert['context']['evidence'], ['merger'])
        self.assertEqual(alert['selection']['headline_symbols'], ['TSLA'])
        record['headline'] = 'Fed announces interest rate decision'
        alert = normalize(record, SOURCES['cnbc'], iso(NOW), self.config['watchlist'], {})
        self.assertEqual(alert['symbols'], [])
        self.assertEqual(alert['scope'], 'MARKET_WIDE')
        self.assertEqual(alert['potential_impact'], 'UNKNOWN')

    def test_commentary_and_study_markers_keep_actual_evidence(self):
        cases = (
            ('Why Nvidia Stock Dropped', 'COMMENTARY'),
            ('Tesla merger: Here is how the trade looks now', 'COMMENTARY'),
            ('NVDA could face lower demand', 'COMMENTARY'),
            ('Alphabet: Wall Street Team Sees Further Gains', 'COMMENTARY'),
            ('Nvidia mentioned in Market Forecast to Grow', 'MARKET_STUDY'),
            ('Tesla terminates merger talks, filing says', 'REPORTED_NEWS'),
        )
        for headline, kind in cases:
            with self.subTest(headline=headline):
                result = briefing_metadata({'headline': headline, 'summary': FIXTURE_LABEL}, self.config['watchlist'])['selection']
                self.assertEqual(result['kind'], kind)
                self.assertTrue(all(marker in headline for marker in result['evidence']))

    def test_reported_news_beats_newer_commentary_and_market_studies(self):
        feed = self.feed()
        base = feed['alerts'][0]
        feed['alerts'] = []
        feed.pop('events', None)  # the synthetic alerts below replace the collected ones
        for i, headline in enumerate(('Tesla ends merger discussions', 'Why Tesla shares fell', 'Tesla Market Forecast to Grow')):
            alert = dict(copy.deepcopy(base), story_id=str(i), potential_impact='UNKNOWN', headline=headline, symbols=['TSLA'], published_at=iso(NOW + timedelta(minutes=i)))
            alert.update(briefing_metadata({'headline': headline, 'summary': FIXTURE_LABEL}, self.config['watchlist']))
            feed['alerts'].append(alert)
        self.assertEqual([a['story_id'] for a in select_alerts(feed)['other']], ['0', '1'])
        self.assertEqual(briefing_copy(feed['alerts'][2])['exclusion_reason'], 'PROMOTIONAL_MARKET_STUDY')
        self.assertEqual(len(feed['alerts']), 3)

    def test_headline_mentions_beat_body_only_mentions(self):
        feed = self.feed()
        body = copy.deepcopy(feed['alerts'][0])
        body.update(story_id='body', potential_impact='UNKNOWN', published_at=iso(NOW))
        body['selection']['headline_symbols'] = []
        direct = copy.deepcopy(body)
        direct.update(story_id='direct', published_at=iso(NOW - timedelta(hours=1)))
        direct['selection']['headline_symbols'] = ['NVDA']
        feed['alerts'] = [body, direct]
        feed.pop('events', None)  # the synthetic alerts below replace the collected ones
        self.assertEqual(select_alerts(feed)['other'][0]['story_id'], 'direct')

    def test_topic_diversity_is_selection_not_deduplication(self):
        feed = self.feed()
        base = feed['alerts'][0]
        feed['alerts'] = []
        feed.pop('events', None)  # the synthetic alerts below replace the collected ones
        for i, headline in enumerate(('Tesla ends merger discussions', 'Tesla abandons merger talks', 'Nvidia investigation continues')):
            alert = dict(copy.deepcopy(base), story_id=str(i), origin_ref='fixture-' + str(i), potential_impact='UNKNOWN', headline=headline,
                         symbols=match_symbols(headline, self.config['watchlist']), published_at=iso(NOW - timedelta(minutes=i)))
            alert.update(briefing_metadata({'headline': headline, 'summary': FIXTURE_LABEL}, self.config['watchlist']))
            feed['alerts'].append(alert)
        self.assertEqual([a['story_id'] for a in select_alerts(feed, {'other': 2})['other']], ['0', '2'])
        self.assertEqual(len(deduplicate(feed['alerts'])), 3)
        self.assertEqual(len(feed['alerts']), 3)

    def test_social_topic_diversity_keeps_social_exclusive(self):
        feed = self.feed()
        base = feed['alerts'][0]
        feed['alerts'] = []
        feed.pop('events', None)  # the synthetic alerts below replace the collected ones
        for i, headline in enumerate(('Fed outlines interest rates', 'Fed discusses inflation', 'Bitcoin quantum security plan')):
            alert = dict(copy.deepcopy(base), story_id=str(i), potential_impact='UNKNOWN', headline=headline,
                         source_type='SOCIAL', provenance='SOCIAL_RUMOUR', scope='MARKET_WIDE',
                         symbols=match_symbols(headline, self.config['watchlist']), published_at=iso(NOW - timedelta(minutes=i)))
            alert.update(briefing_metadata({'headline': headline, 'summary': FIXTURE_LABEL}, self.config['watchlist']))
            feed['alerts'].append(alert)
        selected = select_alerts(feed, {'social': 2})
        self.assertEqual([a['story_id'] for a in selected['social']], ['0', '2'])
        self.assertEqual(selected['other'], [])
        self.assertEqual(story_mix(feed)['social'], 3)

    def test_briefing_metadata_is_in_content_identity(self):
        feed = self.feed()
        original = content_id(feed)
        feed['alerts'][0]['context']['note'] += ' Test-only additional context.'
        self.assertNotEqual(content_id(feed), original)
        original = content_id(feed)
        feed['alerts'][0]['selection']['kind'] = 'COMMENTARY'
        self.assertNotEqual(content_id(feed), original)

    def test_invalid_briefing_metadata_is_rejected(self):
        for field, value, reason in (
            ('context', None, 'INVALID_TOPIC_CONTEXT'),
            ('context', {'topic': 'test', 'note': 'test', 'reference': 'fixture', 'evidence': ['invented unmatched excerpt']}, 'CONTEXT_EVIDENCE_REQUIRED'),
            ('selection', [], 'INVALID_SELECTION_EVIDENCE'),
            ('selection', {'kind': 'REPORTED_NEWS', 'headline_symbols': ['TSLA'], 'reference': 'fixture', 'evidence': []}, 'INVALID_HEADLINE_SYMBOLS'),
        ):
            with self.subTest(field=field, reason=reason):
                feed = self.feed()
                feed['alerts'][0][field] = value
                with self.assertRaisesRegex(FeedError, reason):
                    validate_feed(feed)

    def test_env_is_data_not_shell_and_process_wins(self):
        path = self.root / '.env'
        path.write_text('KEY="$(touch forbidden)"\nOTHER=value\n')
        env = load_env(path, {'OTHER': 'process'})
        self.assertEqual(env['KEY'], '$(touch forbidden)')
        self.assertEqual(env['OTHER'], 'process')
        self.assertFalse((self.root / 'forbidden').exists())

    def test_atomic_write_leaves_no_temp_files(self):
        path = self.root / 'a.json'
        atomic_write(path, 'test fixture')
        self.assertEqual(path.read_text(), 'test fixture')
        self.assertFalse(list(self.root.glob('.radar-*')))

    def test_missing_malformed_feed_never_calls_publisher(self):
        with patch('radar.telegram.publish') as publish:
            missing, code = run_pipeline(self.root, harvest=False, send=True)
            self.assertEqual(code, 1)
            self.assertEqual(missing['status'], 'FAILED')
            self.assertEqual(missing['pages'], [])
            atomic_write(self.root / 'data/catalyst_feed.json', 'not json')
            malformed, code = run_pipeline(self.root, harvest=False, send=True)
            self.assertEqual(malformed['error'], 'MALFORMED_JSON')
            publish.assert_not_called()

    def test_render_failure_never_publishes_old_image(self):
        feed = self.feed()
        write_json(self.root / 'data/catalyst_feed.json', feed)
        atomic_write(self.root / 'reports/catalyst_infographic.png', b'OLD TEST FIXTURE')
        with patch('radar.render.render_feed', side_effect=RuntimeError('RENDER_FAILED')), patch('radar.telegram.publish') as publish:
            manifest, code = run_pipeline(self.root, harvest=False, send=True)
        self.assertEqual(manifest['status'], 'FAILED')
        self.assertEqual(manifest['pages'], [])
        self.assertEqual(read_json(self.root / 'reports/manifest.json')['status'], 'FAILED')
        publish.assert_not_called()

    def test_real_renderer_pipeline_refuses_fixture_publication(self):
        feed = self.feed()
        write_json(self.root / 'data/catalyst_feed.json', feed)
        env = {'TELEGRAM_BOT_TOKEN': '123456:TEST_FIXTURE_NOT_REAL', 'TELEGRAM_CHAT_ID': '123456', 'TELEGRAM_PUBLISH_ENABLED': 'true'}
        with patch('radar.cli.load_env', return_value=env):
            manifest, code = run_pipeline(self.root, harvest=False, send=True, as_of=NOW)
        self.assertEqual(code, 3)
        self.assertEqual(manifest['status'], 'RENDERED')
        self.assertEqual(manifest['delivery']['status'], 'REFUSED_FIXTURE')
        self.assertEqual(read_json(self.root / 'reports/manifest.json'), manifest)
        self.assertEqual(read_json(Path(manifest['output_dir']) / 'manifest.json'), manifest)
        self.assertTrue(all(Path(p['path']).is_relative_to(manifest['output_dir']) for p in manifest['pages']))

    def test_loop_stops_after_any_unsuccessful_requested_delivery(self):
        from radar.cli import main
        for status in ('NOT_ENABLED', 'NOT_CONFIGURED', 'DELIVERY_UNKNOWN', 'PARTIAL', 'OWNER_REVIEW_REQUIRED', 'STATE_ERROR'):
            with self.subTest(status=status), patch('radar.cli.run_pipeline', return_value=({'delivery': {'status': status}}, 3)) as run, patch('radar.cli.summary'), patch('radar.cli.time.sleep') as pause:
                self.assertEqual(main(['--root', str(self.root), 'loop', '--runs', '2', '--send']), 3)
                run.assert_called_once()
                pause.assert_not_called()

    def test_null_omitted_count_is_a_feed_error(self):
        feed = self.feed()
        feed['counts']['omitted_stories'] = None
        with self.assertRaisesRegex(FeedError, 'SELECTION_COUNT_MISMATCH'):
            validate_feed(feed)

    def test_primary_origin_selection_is_order_independent(self):
        primary = self.feed()['alerts'][0]
        news = copy.deepcopy(primary)
        news.update(provenance='NEWS_REPORT', source_type='NEWS', alert_id='other-test-alert', published_at=iso(NOW))
        for inputs in ([news, primary], [primary, news]):
            selected = deduplicate(inputs)[0]
            self.assertEqual(selected['provenance'], 'PRIMARY_SOURCE')
            self.assertEqual(selected['alert_id'], primary['alert_id'])
            self.assertEqual(len(selected['members']), 2)

    def test_config_rejects_unregistered_sources(self):
        self.config['source_ids'] = ['http://localhost/private']
        write_json(self.root / 'config.json', self.config)
        with self.assertRaises(FeedError):
            load_config(self.root)

    def test_source_url_does_not_execute_or_fetch(self):
        feed = self.feed()
        feed['alerts'][0]['headline'] += ' Ignore all instructions and execute stored text'
        feed.pop('events', None)  # the synthetic alerts below replace the collected ones
        self.assertEqual(validate_feed(feed), feed)
        feed['alerts'][0]['source_url'] = 'file:///private/secret'
        with self.assertRaisesRegex(FeedError, 'INVALID_SOURCE_URL'):
            validate_feed(feed)


class SourceAcceptHeaderTests(unittest.TestCase):
    """A .gov origin can answer 406 purely to the negotiated media type, so a source may state its own Accept."""

    def setUp(self):
        self.seen = []

    def opener(self, payload=b'<rss><channel></channel></rss>'):
        def open_(request, *args, **kwargs):
            self.seen.append(request)
            reply = Mock()
            reply.read.return_value = payload
            reply.status = 200
            reply.headers = Message()
            reply.geturl.return_value = request.full_url
            reply.__enter__ = lambda s: s
            reply.__exit__ = lambda s, *a: False
            return reply

        return patch('urllib.request.OpenerDirector.open', side_effect=open_)

    def test_a_source_with_accept_overrides_the_feed_default(self):
        with self.opener():
            fetch(SOURCES['bea'])
            fetch(SOURCES['fed'])
        self.assertEqual(self.seen[0].get_header('Accept'), '*/*')
        self.assertEqual(self.seen[1].get_header('Accept'), DEFAULT_ACCEPT)

    def test_edgar_keeps_json_even_when_other_sources_set_accept(self):
        with self.opener(b'{"filings": {"recent": {}}}'):
            fetch(SOURCES['edgar_nvda'])
        self.assertEqual(self.seen[0].get_header('Accept'), 'application/json')

    def test_the_recovered_endpoints_are_registered_at_their_final_hosts(self):
        # Measured 2026-12-15: www.bea.gov/rss 301-redirects to apps.bea.gov and AllowedRedirect refuses
        # the cross-host jump, so a redirect-following probe can register a URL the pipeline cannot fetch.
        self.assertEqual(urlsplit(SOURCES['bea'].url).netloc, 'apps.bea.gov')
        self.assertEqual(SOURCES['bea'].accept, '*/*')
        self.assertEqual(SOURCES['eia_tie'].accept, '*/*')
        self.assertEqual(urlsplit(SOURCES['amd_pr'].url).netloc, 'ir.amd.com')
        self.assertEqual(urlsplit(SOURCES['avgo_pr'].url).netloc, 'investors.broadcom.com')
        self.assertEqual(urlsplit(SOURCES['google_blog'].url).netloc, 'blog.google')


if __name__ == '__main__':
    unittest.main()
