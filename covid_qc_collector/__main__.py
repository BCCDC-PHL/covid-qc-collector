#!/usr/bin/env python

import argparse
import datetime
import json
import logging
import logging.handlers
import math
import os
import signal
import sys
import threading
import traceback

from typing import Optional

import covid_qc_collector.config
import covid_qc_collector.core as core

DEFAULT_SCAN_INTERVAL_SECONDS = 3600.0
MAX_SCAN_INTERVAL_SECONDS = 365 * 24 * 3600.0

LOG_FORMAT = '{"timestamp": "%(asctime)s.%(msecs)03d", "level": "%(levelname)s", "module": "%(module)s", "function_name": "%(funcName)s", "line_num": %(lineno)d, "message": %(message)s}'


def make_log_handler(log_file: Optional[str] = None, log_retention_days: int = 90) -> logging.Handler:
    """
    Make the handler that log records are written to.

    If a log file is given, logs are appended to it (so restarting doesn't overwrite
    it), and it's rotated at midnight. Rotated logs are named with the date they
    cover (eg. 'covid-qc-collector.log.jsonl.2026-10-05').

    :param log_file: Path to the log file. If None, log to stderr.
    :type log_file: Optional[str]
    :param log_retention_days: Number of rotated log files to keep. 0 keeps all of them.
    :type log_retention_days: int
    :return: The log handler.
    :rtype: logging.Handler
    """
    if log_file is None:
        return logging.StreamHandler()

    os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)

    return logging.handlers.TimedRotatingFileHandler(
        log_file, when='midnight', backupCount=log_retention_days, encoding='utf-8')


def install_signal_handlers() -> threading.Event:
    """
    Request a graceful shutdown on SIGINT (Ctrl-C) or SIGTERM.

    The first signal sets the returned event, which is checked between runs and
    while waiting for the next scan. The default handlers are then restored, so a
    second signal stops the process immediately.

    :return: Event that is set when a shutdown has been requested.
    :rtype: threading.Event
    """
    stop = threading.Event()

    # Python runs signal handlers in the main thread, in between whatever else it's doing. It may be
    # writing a log entry or holding the lock in `stop`, so logging or setting `stop` in a handler could fail or
    # deadlock. If it's just about to wait, the handler may not run until it's finished waiting.
    # So we have the signal number written to a pipe as soon as it arrives, and act on it in another thread.
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    signal.set_wakeup_fd(write_fd)

    def wait_for_signal():
        signum = os.read(read_fd, 1)[0]
        try:
            logging.info(json.dumps({"event_type": "shutdown_requested", "signal": signal.Signals(signum).name}))
        finally:
            stop.set()

    threading.Thread(target=wait_for_signal, daemon=True).start()

    def restore_default_handlers(signum, frame):
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)

    signal.signal(signal.SIGINT, restore_default_handlers)
    signal.signal(signal.SIGTERM, restore_default_handlers)

    return stop


def reload_config(config_path: str, previous: dict[str, object]) -> dict[str, object]:
    """
    Reload the config file. If it can't be loaded, log an error and keep using
    the last valid config.

    :param config_path: Path to the config file.
    :type config_path: str
    :param previous: The last config that was loaded successfully.
    :type previous: dict[str, object]
    :return: The newly-loaded config, or `previous` if loading failed.
    :rtype: dict[str, object]
    """
    try:
        config = covid_qc_collector.config.load_config(config_path)
    except Exception as e:
        logging.error(json.dumps({"event_type": "load_config_failed", "config_file": os.path.abspath(config_path), "error": str(e), "traceback": traceback.format_exc()}))
        return previous

    logging.info(json.dumps({"event_type": "config_loaded", "config_file": os.path.abspath(config_path)}))

    return config


def get_scan_interval_seconds(config: dict[str, object]) -> float:
    """
    Get the scan interval from the config, falling back to the default if it is
    missing or invalid (not a number, not positive, or too long to wait for).

    :param config: Application config.
    :type config: dict[str, object]
    :return: Number of seconds to wait between scans.
    :rtype: float
    """
    configured_interval = config.get('scan_interval_seconds', DEFAULT_SCAN_INTERVAL_SECONDS)
    try:
        scan_interval_seconds = float(configured_interval)
    except (TypeError, ValueError, OverflowError):
        scan_interval_seconds = math.nan

    # Comparisons with NaN are always false.
    if 0 < scan_interval_seconds <= MAX_SCAN_INTERVAL_SECONDS:
        return scan_interval_seconds

    logging.warning(json.dumps({
        "event_type": "invalid_scan_interval",
        "scan_interval_seconds": str(configured_interval),
        "default_scan_interval_seconds": DEFAULT_SCAN_INTERVAL_SECONDS,
    }))

    return DEFAULT_SCAN_INTERVAL_SECONDS


def run_scan(config_path: str, config: dict[str, object], stop: threading.Event) -> dict[str, object]:
    """
    Run one complete scan. A failure while collecting outputs for one run is
    logged, and the scan moves on to the next run. Any other failure propagates
    to the caller and ends this scan.

    The index of collected runs is written before and after collecting, so that it reflects
    any data that was deleted since the last scan, and any that this scan collected.

    :param config_path: Path to the config file, reloaded before each run.
    :type config_path: str
    :param config: Application config.
    :type config: dict[str, object]
    :param stop: Event that is set when a shutdown has been requested.
    :type stop: threading.Event
    :return: The most recently loaded config.
    :rtype: dict[str, object]
    """
    core.create_output_dirs(config)

    scan_start_timestamp = datetime.datetime.now()

    core.write_missing_run_summaries(config)
    core.write_plates_by_run_file(config)

    for analysis_dir in core.scan(config):
        if stop.is_set():
            core.write_plates_by_run_file(config)
            logging.info(json.dumps({"event_type": "scan_interrupted"}))
            return config
        # core.scan yields None for directories that it skips.
        if analysis_dir is None:
            continue
        config = reload_config(config_path, config)
        run_id = os.path.basename(analysis_dir['path'])
        # The run may have been excluded since the scan started.
        if run_id in config['excluded_runs']:
            continue
        try:
            core.collect_outputs(config, analysis_dir)
            # Updated on every scan, in case the samplesheet or fastq files have changed.
            core.write_run_summary(config, run_id)
        except Exception as e:
            logging.error(json.dumps({
                "event_type": "collect_outputs_failed",
                "sequencing_run_id": run_id,
                "analysis_dir_path": analysis_dir['path'],
                "error": str(e),
                "traceback": traceback.format_exc(),
            }))

    core.write_plates_by_run_file(config)

    scan_duration_seconds = (datetime.datetime.now() - scan_start_timestamp).total_seconds()
    logging.info(json.dumps({"event_type": "scan_complete", "scan_duration_seconds": scan_duration_seconds}))

    return config


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('-c', '--config', required=True)
    parser.add_argument('--log-level')
    parser.add_argument('--log-file', help='Append logs to this file, rotated daily at midnight (default: log to stderr)')
    parser.add_argument('--log-retention-days', type=int, default=90, help='Number of rotated log files to keep. 0 keeps all of them (default: 90)')
    args = parser.parse_args()

    try:
        log_level = getattr(logging, args.log_level.upper())
    except AttributeError as e:
        log_level = logging.INFO

    logging.basicConfig(
        format=LOG_FORMAT,
        datefmt='%Y-%m-%dT%H:%M:%S',
        level=log_level,
        handlers=[make_log_handler(args.log_file, args.log_retention_days)],
    )
    logging.debug(json.dumps({"event_type": "debug_logging_enabled"}))

    # If the config can't be loaded at startup, there's nothing useful we can do.
    config = reload_config(args.config, None)
    if config is None:
        return 1

    stop = install_signal_handlers()

    try:
        while True:
            try:
                config = run_scan(args.config, config, stop)
            except Exception as e:
                # Eg. the analysis or output dir is temporarily unavailable.
                # Log it and try again on the next scan.
                logging.error(json.dumps({"event_type": "scan_failed", "error": str(e), "traceback": traceback.format_exc()}))

            # Returns early (True) if a shutdown is requested while we're waiting.
            if stop.wait(get_scan_interval_seconds(config)):
                break
            config = reload_config(args.config, config)
    except KeyboardInterrupt:
        # A second Ctrl-C after a shutdown was already requested.
        logging.warning(json.dumps({"event_type": "shutdown_forced"}))
        return 130

    logging.info(json.dumps({"event_type": "shutdown_complete"}))

    return 0


if __name__ == '__main__':
    sys.exit(main())
