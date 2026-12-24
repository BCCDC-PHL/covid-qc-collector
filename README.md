# covid-qc-collector
Collect QC data from COVID-19 genomic analyses, for loading into the [BCCDC-PHL/covid-qc](https://github.com/BCCDC-PHL/covid-qc) site.

# Installation

# Usage
Start the tool as follows:

```bash
covid-qc-collector --config config.json
```

See the Configuration section of this document for details on preparing a configuration file.

More detailed logs can be produced by controlling the log level using the `--log-level` flag:

```bash
covid-qc-collector --config config.json --log-level debug
```

# Configuration
This tool takes a single config file, in JSON format, with the following structure:

```json
{
  "sequencer_output_dirs": [
    "/path/to/sequencer-01/output"
  ],
  "fastq_input_dir": "/path/to/fastq_input_by_run",
  "analysis_output_dir": "/path/to/analysis_by_run",
  "excluded_runs_list": "/path/to/excluded_runs.csv",
  "output_dir": "/path/to/output",
  "scan_interval_seconds": 3600
}
```

# Logging
This tool outputs [structured logs](https://www.honeycomb.io/blog/structured-logging-and-your-team/) in [JSON Lines](https://jsonlines.org/) format:

Every log line should include the fields:

- `timestamp`
- `level`
- `module`
- `function_name`
- `line_num`
- `message`

...and the contents of the `message` key will be a JSON object that includes at `event_type`. The remaining keys inside the `message` will vary by event type.

```json
{"timestamp": "2022-09-22T11:32:52.287", "level": "INFO", "module": "core", "function_name": "scan", "line_num": 56, "message": {"event_type": "scan_start"}}
```

## Log files

By default, logs are written to stderr. To write them to a file instead, use the `--log-file` flag:

```
covid-qc-collector --config config.json --log-file logs/covid-qc-collector.log.jsonl
```

The log file is appended to (not overwritten) when the tool is restarted, and it's rotated at midnight.
Each rotated log is named with the date it covers (eg. `covid-qc-collector.log.jsonl.2026-10-05`).
The last 90 rotated logs are kept, and older ones are deleted. This can be changed with `--log-retention-days` (use `0` to keep all of them).

## Running as a service

[`systemd/covid-qc-collector.service`](systemd/covid-qc-collector.service) runs the collector as a systemd user service. Check the paths in it, then install and start it:

```
mkdir -p ~/.config/systemd/user
cp systemd/covid-qc-collector.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable covid-qc-collector
systemctl --user restart covid-qc-collector
```

For the service to run while the user isn't logged in, lingering must be enabled for the user (`loginctl enable-linger`).

If the service fails before it can write to its log file (eg. because of a wrong path), `systemctl --user status covid-qc-collector` shows the exit status.
Run the `ExecStart` command by hand to see the error.
