import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import covid_qc_collector.__main__ as main
import covid_qc_collector.config
import covid_qc_collector.core as core

RUN_1 = '240101_M00123_0001_000000000-ABCDE'
RUN_2 = '240102_M00123_0002_000000000-ABCDE'


class CollectorTestCase(unittest.TestCase):
    """
    Sets up an empty analysis dir, output dir and config in a temporary directory.
    """
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.config = {
            'analysis_by_run_dir': os.path.join(self.dir, 'analysis'),
            'output_dir': os.path.join(self.dir, 'output'),
            'sequencer_output_dirs': [os.path.join(self.dir, 'miseq')],
            'fastq_input_dir': os.path.join(self.dir, 'fastq'),
            'artic_output_version': '1.3',
        }
        os.makedirs(self.config['analysis_by_run_dir'])
        self.config_path = self.write('config.json', json.dumps(self.config))
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def write(self, path, text='{}'):
        path = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)
        return path

    def read_output(self, *path):
        with open(os.path.join(self.config['output_dir'], *path)) as f:
            return json.load(f)

    def output_exists(self, *path):
        return os.path.exists(os.path.join(self.config['output_dir'], *path))

    def run_scan(self):
        config = covid_qc_collector.config.load_config(self.config_path)
        return main.run_scan(self.config_path, config, threading.Event())


class TestFindLatestVersion(unittest.TestCase):
    def test_versions_are_compared_numerically(self):
        dirs = ['/a/x-v0.10-output', '/a/x-v0.2-output', '/a/x-v0.9.1-output']
        for order in (dirs, dirs[::-1]):
            self.assertEqual('/a/x-v0.10-output', core.find_latest_version(order))

    def test_no_dirs(self):
        self.assertIsNone(core.find_latest_version([]))


class TestScanInterval(CollectorTestCase):
    def test_scan_interval(self):
        self.assertEqual(10.0, main.get_scan_interval_seconds({'scan_interval_seconds': '10'}))
        for value in [0, -1, 'nan', 1e12, None, 'soon']:
            with self.subTest(value=value):
                self.assertEqual(3600.0, main.get_scan_interval_seconds({'scan_interval_seconds': value}))


class TestLogFile(CollectorTestCase):
    def test_log_file_is_appended_to_and_rotated(self):
        log_file = os.path.join(self.dir, 'logs', 'collector.log.jsonl')
        for _ in range(2):
            handler = main.make_log_handler(log_file, 1)
            handler.emit(logging.makeLogRecord({'msg': 'line'}))
            handler.close()
        with open(log_file) as f:
            self.assertEqual('line\nline\n', f.read())

        # A log that was last written on an earlier day is rotated, even if the
        # collector wasn't running at midnight. Only one rotated log is kept.
        two_days_ago = time.time() - 2 * 24 * 3600
        os.utime(log_file, (two_days_ago, two_days_ago))
        self.write('logs/collector.log.jsonl.2020-01-01', 'old')
        handler = main.make_log_handler(log_file, 1)
        handler.emit(logging.makeLogRecord({'msg': 'new'}))
        handler.close()
        with open(log_file) as f:
            self.assertEqual('new\n', f.read())
        rotated = [name for name in os.listdir(os.path.dirname(log_file)) if name != 'collector.log.jsonl']
        self.assertEqual(1, len(rotated))
        self.assertNotIn('collector.log.jsonl.2020-01-01', rotated)


class TestSignalHandlers(unittest.TestCase):
    def run_script(self, script):
        script = 'import logging, os, signal, sys, threading\nfrom covid_qc_collector.__main__ import install_signal_handlers\n' + script
        result = subprocess.run(
            [sys.executable, '-W', 'ignore', '-c', script],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), timeout=30)
        self.assertEqual(0, result.returncode)

    def test_signal_while_main_thread_is_logging_or_starting_to_wait(self):
        # It holds these locks at those times.
        self.run_script("""
class Handler(logging.Handler):
    def emit(self, record):
        logged_by_main_thread.append(threading.current_thread() is threading.main_thread())

logged_by_main_thread = []
handler = Handler()
logging.basicConfig(level=logging.INFO, handlers=[handler])
stop = install_signal_handlers()
with handler.lock, stop._cond:
    signal.raise_signal(signal.SIGTERM)
sys.exit(0 if stop.wait(10) and logged_by_main_thread == [False] else 1)
""")

    def test_signal_that_does_not_interrupt_waiting(self):
        # As happens if it arrives just before the main thread starts to wait. Blocking the signal in the
        # main thread has the same effect, since another thread receives it.
        self.run_script("""
stop = install_signal_handlers()
threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])
sys.exit(0 if stop.wait(5) else 1)
""")


class TestDaemon(CollectorTestCase):
    def start(self):
        process = subprocess.Popen(
            [sys.executable, '-W', 'ignore', '-m', 'covid_qc_collector', '--config', self.config_path],
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_logs_json_and_shuts_down_on_sigterm(self):
        process = self.start()
        entries = []
        for line in process.stderr:
            entries.append(json.loads(line))
            if entries[-1]['message']['event_type'] == 'scan_complete':
                process.send_signal(signal.SIGTERM)
        self.assertEqual(0, process.wait(timeout=30))
        self.assertEqual('shutdown_complete', entries[-1]['message']['event_type'])
        self.assertLessEqual({'timestamp', 'level', 'module', 'function_name', 'line_num'}, set(entries[0]))

    def test_failed_scan_does_not_stop_the_process(self):
        os.rmdir(self.config['analysis_by_run_dir'])
        process = self.start()
        for line in process.stderr:
            if json.loads(line)['message']['event_type'] == 'scan_failed':
                break
        time.sleep(0.2)
        self.assertIsNone(process.poll())

    def test_invalid_config_at_startup(self):
        self.write('config.json', '{')
        self.assertEqual(1, self.start().wait(timeout=30))


ARTIC_QC_HEADER = 'sample_name,pct_N_bases,pct_covered_bases,longest_no_N_run,num_aligned_reads,fasta,bam,qc_pass\n'


class TestCollect(CollectorTestCase):
    def add_run(self, run_id, artic_qc=None):
        artic_dir = f'analysis/{run_id}/ncov2019-artic-nf-v1.3-output'
        self.write(f'{artic_dir}/analysis_complete.json')
        self.write(f'{artic_dir}/ncov-tools-v1.5-output/analysis_complete.json')
        if artic_qc is None:
            artic_qc = ARTIC_QC_HEADER + 'R1234567890-101-A-A01,1.0,99.0,29000,5000,a.fa,a.bam,TRUE\n'
        self.write(f'{artic_dir}/{run_id}.qc.csv', artic_qc)
        self.write(f'miseq/{run_id}/SampleSheet.csv', 'S1,R1234567890-101-A-A01,\n')
        for filename in ['S1_R1.fastq.gz', 'S1_R2.fastq.gz', 'Undetermined_R1.fastq.gz', 'Undetermined_R2.fastq.gz']:
            self.write(f'fastq/{run_id}/{filename}', '')

    def test_collects_artic_qc_and_plates(self):
        self.add_run(RUN_1)
        self.run_scan()
        self.assertEqual(
            [{'run_id': RUN_1, 'num_fastq_symlink_pairs': 1, 'num_covid19_production_samples_in_samplesheet': 1, 'plate_ids': [101]}],
            self.read_output('plates_by_run.json'))
        artic_qc = self.read_output('artic-qc', RUN_1 + '_qc.json')
        self.assertEqual(['R1234567890-101-A-A01'], [record['library_id'] for record in artic_qc])

    def update_config(self, **changes):
        self.config.update(changes)
        self.write('config.json', json.dumps(self.config))

    def test_collected_runs_stay_listed(self):
        self.add_run(RUN_1)
        self.run_scan()
        index = self.read_output('plates_by_run.json')
        self.assertEqual([RUN_1], [run['run_id'] for run in index])

        self.update_config(excluded_runs_list=self.write('excluded.csv', RUN_1 + '\n'))
        self.run_scan()
        self.assertEqual(index, self.read_output('plates_by_run.json'))

        # Moved on to new input dirs
        self.update_config(**{key: os.path.join(self.dir, 'new', key) for key in ['analysis_by_run_dir', 'fastq_input_dir']})
        os.makedirs(self.config['analysis_by_run_dir'])
        self.run_scan()
        self.assertEqual(index, self.read_output('plates_by_run.json'))

        # Taken off the site
        os.remove(os.path.join(self.config['output_dir'], 'artic-qc', RUN_1 + '_qc.json'))
        self.run_scan()
        self.assertEqual([], self.read_output('plates_by_run.json'))

    def test_runs_collected_before_summaries_were_added(self):
        self.add_run(RUN_1)
        self.add_run(RUN_2)
        self.run_scan()
        index = self.read_output('plates_by_run.json')
        for run_id in [RUN_1, RUN_2]:
            os.remove(core.run_summary_path(self.config, run_id))
        shutil.rmtree(os.path.join(self.dir, 'miseq', RUN_2))
        shutil.rmtree(os.path.join(self.dir, 'fastq', RUN_2))
        self.update_config(excluded_runs_list=self.write('excluded.csv', f'{RUN_1}\n{RUN_2}\n'))
        self.run_scan()
        self.assertEqual([
            index[0],
            {**index[1], 'num_fastq_symlink_pairs': None, 'num_covid19_production_samples_in_samplesheet': None},
        ], self.read_output('plates_by_run.json'))

    def test_counts_are_updated_but_not_lost(self):
        self.add_run(RUN_1)
        self.run_scan()
        self.write(f'miseq/{RUN_1}/SampleSheet.csv', 'S1,R1234567890-101-A-A01,\nS2,R1234567891-101-A-A02,\n')
        shutil.rmtree(os.path.join(self.dir, 'fastq', RUN_1))
        self.run_scan()
        run = self.read_output('plates_by_run.json')[0]
        self.assertEqual(2, run['num_covid19_production_samples_in_samplesheet'])
        self.assertEqual(1, run['num_fastq_symlink_pairs'])

    def test_runs_with_only_controls_are_not_listed(self):
        self.add_run(RUN_1, artic_qc=ARTIC_QC_HEADER + 'NEG20240101-nCoVWGS-1-A,99.0,1.0,0,5,a.fa,a.bam,FALSE\n')
        self.run_scan()
        self.assertTrue(self.output_exists('artic-qc', RUN_1 + '_qc.json'))
        self.assertEqual([], self.read_output('plates_by_run.json'))

    def test_unrecognized_directories_are_skipped(self):
        self.add_run(RUN_1)
        self.add_run('not-a-run')
        found = [d['path'] for d in core.find_analysis_dirs({**self.config, 'excluded_runs': set()}) if d]
        self.assertEqual([RUN_1], [os.path.basename(path) for path in found])

    def test_failure_in_one_run_does_not_stop_the_scan(self):
        # The plate number can't be parsed, so this run fails when listing plates and when collecting outputs.
        self.add_run(RUN_1, artic_qc=ARTIC_QC_HEADER + 'BADID,1.0,99.0,29000,5000,a.fa,a.bam,TRUE\n')
        self.add_run(RUN_2)
        self.run_scan()
        self.assertFalse(self.output_exists('artic-qc', RUN_1 + '_qc.json'))
        self.assertTrue(self.output_exists('artic-qc', RUN_2 + '_qc.json'))
        self.assertEqual([RUN_2], [run['run_id'] for run in self.read_output('plates_by_run.json')])


if __name__ == '__main__':
    unittest.main()
