import glob
import json
import logging
import os
import re
import shutil
import traceback

from typing import Iterator, Optional

import covid_qc_collector.parsers as parsers
import covid_qc_collector.samplesheet as samplesheet


ILLUMINA_RUN_ID_REGEXES = {
    'miseq': r"\d{6}_M\d{5}_\d+_\d{9}-[A-Z0-9]{5}",
    'nextseq': r"\d{6}_VH\d{5}_\d+_[A-Z0-9]{9}",
    'i100': r"\d{8}_SH\d{5}_\d+_[A-Z0-9]{10}-[A-Z0-9]{3}"
}

ARTIC_QC_SUFFIX = '_qc.json'
RUN_SUMMARY_SUFFIX = '_summary.json'

def write_json_atomic(path: str, obj: object) -> None:
    """
    Write `obj` to `path` as JSON, via a temporary file that is renamed over
    `path`, so that readers never see a partially-written file.

    :param path: Destination file path.
    :type path: str
    :param obj: JSON-serializable object to write.
    :type obj: object
    :return: None
    :rtype: None
    """
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w') as f:
        json.dump(obj, f, indent=2)
        f.write('\n')
    os.replace(tmp_path, path)


def find_latest_version(output_dirs: list[str]) -> Optional[str]:
    """
    Find the output directory with the highest pipeline version. Versions are
    compared numerically, so v0.10 is later than v0.9.

    :param output_dirs: Output directories, named like '<pipeline>-v<version>-output'
    :type output_dirs: list[str]
    :return: Path to the latest output directory, or None if there aren't any.
    :rtype: Optional[str]
    """
    def version_key(output_dir):
        name = os.path.basename(output_dir)
        version = name.split('-v', 1)[-1]
        return [int(n) for n in re.findall(r'\d+', version)], name

    return max(output_dirs, key=version_key, default=None)


def create_output_dirs(config):
    """
    """
    base_outdir = config['output_dir']
    output_dirs = [
        base_outdir,
        os.path.join(base_outdir, 'artic-qc'),
        os.path.join(base_outdir, 'ncov-tools-plots', 'depth-by-position'),
        os.path.join(base_outdir, 'ncov-tools-plots', 'depth-heatmap'),
        os.path.join(base_outdir, 'ncov-tools-plots', 'tree-snps'),
        os.path.join(base_outdir, 'ncov-tools-qc-sequencing'),
        os.path.join(base_outdir, 'ncov-tools-summary'),
        os.path.join(base_outdir, 'run-summary'),
    ]
    for output_dir in output_dirs:
        if not os.path.exists(output_dir):
            os.makedirs(output_dir)    
    

def find_analysis_dirs(config, check_complete=True):
    """
    """
    analysis_by_run_dir = config['analysis_by_run_dir']
    subdirs = os.scandir(analysis_by_run_dir)
    
    for subdir in subdirs:
        run_id = subdir.name
        illumina_run_id_regex_matches = {k: re.match(pattern=v, string=run_id) for k, v in ILLUMINA_RUN_ID_REGEXES.items()}
        matches_illumina_run_id_format = any(x is not None for x in illumina_run_id_regex_matches.values())
        not_excluded = run_id not in config['excluded_runs']
        ready_to_collect = False
        if check_complete:
            latest_artic_output = find_latest_artic_output(subdir)
            if latest_artic_output is not None and os.path.exists(latest_artic_output):
                latest_ncov_tools_output = find_latest_ncov_tools_output(latest_artic_output)
                artic_analysis_complete = os.path.exists(os.path.join(latest_artic_output, 'analysis_complete.json'))
                if latest_ncov_tools_output is not None and os.path.exists(latest_ncov_tools_output):
                    ncov_tools_analysis_complete = os.path.exists(os.path.join(latest_ncov_tools_output, 'analysis_complete.json'))
                    ready_to_collect = artic_analysis_complete and ncov_tools_analysis_complete
        else:
            ready_to_collect = True

        conditions_checked = {
            "is_directory": subdir.is_dir(),
            "matches_illumina_run_id_format": matches_illumina_run_id_format,
            "not_excluded": not_excluded,
            "ready_to_collect": ready_to_collect,
        }
        conditions_met = list(conditions_checked.values())

        analysis_directory_path = os.path.abspath(subdir.path)
        analysis_dir = {
            "path": analysis_directory_path,
        }
        if all(conditions_met):
            logging.info(json.dumps({
                "event_type": "analysis_directory_found",
                "sequencing_run_id": run_id,
                "analysis_directory_path": analysis_directory_path
            }))
            
            yield analysis_dir
        else:
            logging.debug(json.dumps({
                "event_type": "directory_skipped",
                "analysis_directory_path": os.path.abspath(subdir.path),
                "conditions_checked": conditions_checked
            }))
            yield None


def run_summary_path(config: dict[str, object], run_id: str) -> str:
    """
    Path to the summary of a run, which is also its entry in `plates_by_run.json`.

    :param config: Application config.
    :type config: dict[str, object]
    :param run_id: Sequencing run ID.
    :type run_id: str
    :return: Path to the summary.
    :rtype: str
    """
    return os.path.join(config['output_dir'], 'run-summary', run_id + RUN_SUMMARY_SUFFIX)


def get_plate_ids(artic_qc: list[dict[str, object]]) -> list[int]:
    """
    Get the IDs of the plates that a run's libraries are on, not counting controls.

    :param artic_qc: The run's collected artic QC records.
    :type artic_qc: list[dict[str, object]]
    :return: Sorted plate IDs.
    :rtype: list[int]
    """
    return sorted({
        record['plate_id'] for record in artic_qc
        if record.get('plate_id') is not None and not record['library_id'].startswith(('POS', 'NEG'))
    })


def count_fastq_pairs(config: dict[str, object], run_id: str) -> Optional[int]:
    """
    Count the pairs of fastq files that were input to a run's analysis.

    :param config: Application config.
    :type config: dict[str, object]
    :param run_id: Sequencing run ID.
    :type run_id: str
    :return: Number of pairs, or None if the run's fastq input dir doesn't exist.
    :rtype: Optional[int]
    """
    fastq_input_dir = os.path.join(config['fastq_input_dir'], run_id)
    if not os.path.isdir(fastq_input_dir):
        return None
    fastq_input_paths = glob.glob(os.path.join(fastq_input_dir, '*.fastq.gz'))
    fastq_input_paths = [path for path in fastq_input_paths if not re.match(r'Undetermined_R[12]\.fastq\.gz', os.path.basename(path))]

    return len(fastq_input_paths) // 2


def count_samplesheet_samples(config: dict[str, object], run_id: str) -> Optional[int]:
    """
    Count the COVID-19 production samples in a run's samplesheet.

    :param config: Application config.
    :type config: dict[str, object]
    :param run_id: Sequencing run ID.
    :type run_id: str
    :return: Number of samples, or None if there's no samplesheet, or it can't be read.
    :rtype: Optional[int]
    """
    sequencer_type = None
    for seq_type, run_id_regex in ILLUMINA_RUN_ID_REGEXES.items():
        if re.match(run_id_regex, run_id):
            sequencer_type = seq_type

    try:
        samplesheet_path = samplesheet.find_samplesheet_for_run(run_id, config['sequencer_output_dirs'])
        if samplesheet_path and sequencer_type:
            return samplesheet.count_covid19_production_samples_in_samplesheet(samplesheet_path, sequencer_type)
        logging.error(json.dumps({"event_type": "failed_to_find_samplesheet_file", "run_id": run_id}))
    except Exception as e:
        # The run's QC data has still been collected, so it should be listed without the count.
        logging.error(json.dumps({
            "event_type": "count_samplesheet_samples_failed",
            "sequencing_run_id": run_id,
            "error": str(e),
            "traceback": traceback.format_exc(),
        }))

    return None


def write_run_summary(config: dict[str, object], run_id: str) -> None:
    """
    Write (or update) the summary of a run whose artic QC has been collected.

    Runs with no plates (eg. only controls) don't get a summary, so they aren't listed on the site.

    The counts depend on files outside of the output dir, which may be gone by now.
    If so, any count that we already have is kept, otherwise it's null.

    :param config: Application config.
    :type config: dict[str, object]
    :param run_id: Sequencing run ID.
    :type run_id: str
    :return: None
    :rtype: None
    """
    artic_qc_path = os.path.join(config['output_dir'], 'artic-qc', run_id + ARTIC_QC_SUFFIX)
    if not os.path.exists(artic_qc_path):
        return
    with open(artic_qc_path, 'r') as f:
        plate_ids = get_plate_ids(json.load(f))
    if not plate_ids:
        return

    summary_path = run_summary_path(config, run_id)
    previous = {}
    if os.path.exists(summary_path):
        with open(summary_path, 'r') as f:
            previous = json.load(f)

    counts = {
        'num_fastq_symlink_pairs': count_fastq_pairs(config, run_id),
        'num_covid19_production_samples_in_samplesheet': count_samplesheet_samples(config, run_id),
    }
    summary = {'run_id': run_id}
    for key, count in counts.items():
        summary[key] = previous.get(key) if count is None else count
    summary['plate_ids'] = plate_ids

    if summary != previous:
        write_json_atomic(summary_path, summary)
        logging.info(json.dumps({"event_type": "write_run_summary_complete", "run_id": run_id, "dst_file": summary_path}))


def write_missing_run_summaries(config: dict[str, object]) -> None:
    """
    Write a summary for each run that has been collected but doesn't have one.

    These are mostly runs that were collected before we started writing summaries. That
    includes excluded runs: excluding a run only stops it from being scanned.

    :param config: Application config.
    :type config: dict[str, object]
    :return: None
    :rtype: None
    """
    for filename in sorted(os.listdir(os.path.join(config['output_dir'], 'artic-qc'))):
        run_id = filename.removesuffix(ARTIC_QC_SUFFIX)
        if run_id == filename or os.path.exists(run_summary_path(config, run_id)):
            continue
        try:
            write_run_summary(config, run_id)
        except Exception as e:
            # A problem with one run shouldn't stop the others from being listed (or collected).
            logging.error(json.dumps({
                "event_type": "write_run_summary_failed",
                "sequencing_run_id": run_id,
                "error": str(e),
                "traceback": traceback.format_exc(),
            }))


def write_plates_by_run_file(config: dict[str, object]) -> None:
    """
    Write `plates_by_run.json`, the index of runs that the site offers.

    It's built from the summaries of the runs that have been collected, and never from the
    analysis dirs. So a run stays on the site once it's been collected, even if it's later
    excluded to keep scans quick, or its analysis dir is moved or deleted.

    :param config: Application config.
    :type config: dict[str, object]
    :return: None
    :rtype: None
    """
    plates_by_run = []
    for filename in sorted(os.listdir(os.path.join(config['output_dir'], 'run-summary'))):
        run_id = filename.removesuffix(RUN_SUMMARY_SUFFIX)
        # If a run's artic QC has been deleted, then there's nothing for the site to show.
        if run_id == filename or not os.path.exists(os.path.join(config['output_dir'], 'artic-qc', run_id + ARTIC_QC_SUFFIX)):
            continue
        try:
            with open(run_summary_path(config, run_id), 'r') as f:
                plates_by_run.append(json.load(f))
        except (OSError, ValueError) as e:
            logging.error(json.dumps({"event_type": "read_run_summary_failed", "sequencing_run_id": run_id, "error": str(e)}))

    plates_by_run_output_file = os.path.join(config['output_dir'], 'plates_by_run.json')
    write_json_atomic(plates_by_run_output_file, plates_by_run)
    logging.info(json.dumps({"event_type": "write_plates_by_run_file_complete", "plates_by_run_file": plates_by_run_output_file, "num_runs": len(plates_by_run)}))


def scan(config: dict[str, object]) -> Iterator[Optional[dict[str, str]]]:
    """
    Scanning involves looking for all existing runs and...

    :param config: Application config.
    :type config: dict[str, object]
    :return: A run directory to analyze, or None
    :rtype: Iterator[Optional[dict[str, object]]]
    """
    logging.info(json.dumps({"event_type": "scan_start"}))
    for analysis_dir in find_analysis_dirs(config):    
        yield analysis_dir


def find_latest_artic_output(analysis_dir):
    """
    """
    artic_output_dir_glob = "ncov2019-artic-nf-v*-output"
    artic_output_dirs = glob.glob(os.path.join(analysis_dir, artic_output_dir_glob))
    latest_artic_output_dir = None
    if len(artic_output_dirs) > 0:
        latest_artic_output_dir = os.path.abspath(find_latest_version(artic_output_dirs))

    return latest_artic_output_dir


def find_latest_ncov_tools_output(artic_output_dir):
    """
    """
    ncov_tools_output_dir_glob = "ncov-tools-v*-output"
    latest_ncov_tools_output_dir = None
    if artic_output_dir is not None and os.path.exists(artic_output_dir):
        ncov_tools_output_dirs = glob.glob(os.path.join(artic_output_dir, ncov_tools_output_dir_glob))
        if len(ncov_tools_output_dirs) > 0:
            latest_ncov_tools_output_dir = os.path.abspath(find_latest_version(ncov_tools_output_dirs))

    return latest_ncov_tools_output_dir


def get_plate_numbers(ncov_tools_output_path):
    """
    """
    plate_numbers = []
    for plate_path in glob.glob(os.path.join(ncov_tools_output_path, 'by_plate', '*')):
        plate_number = os.path.basename(plate_path)
        plate_numbers.append(plate_number)

    return plate_numbers


def collect_outputs(config: dict[str, object], analysis_dir: Optional[dict[str, str]]):
    """
    

    :param config: Application config.
    :type config: dict[str, object]
    :return: 
    :rtype: 
    """
    logging.info(json.dumps({"event_type": "collect_outputs_start"}))
    run_id = os.path.basename(analysis_dir['path'])

    # artic-qc
    latest_artic_output_path = find_latest_artic_output(analysis_dir['path'])
    artic_qc_src_file = os.path.join(latest_artic_output_path, run_id + '.qc.csv')
    artic_qc_dst_file = os.path.join(config['output_dir'], "artic-qc", run_id + ARTIC_QC_SUFFIX)
    if os.path.exists(artic_qc_src_file) and not os.path.exists(artic_qc_dst_file):
        artic_qc = parsers.parse_artic_qc(artic_qc_src_file, run_id)
        write_json_atomic(artic_qc_dst_file, artic_qc)
        logging.info(json.dumps({
            "event_type": "write_artic_qc_complete",
            "run_id": run_id,
            "src_file": artic_qc_src_file,
            "dst_file": artic_qc_dst_file
        }))

    # ncov-tools-plots
    latest_ncov_tools_output_path = find_latest_ncov_tools_output(latest_artic_output_path)

    # plate numbers for run
    plate_numbers = get_plate_numbers(latest_ncov_tools_output_path)

    # ncov-tools-plots/depth-by-position
    depth_by_position_outdir = os.path.join(config['output_dir'], 'ncov-tools-plots', 'depth-by-position')
    for plate_number in plate_numbers:
        depth_by_position_src_file = os.path.join(latest_ncov_tools_output_path, 'by_plate', plate_number, 'plots', run_id + '_' + plate_number + '_depth_by_position.pdf')
        depth_by_position_dst_file = os.path.join(depth_by_position_outdir, run_id + '_' + plate_number + '_depth_by_position.pdf')
        if os.path.exists(depth_by_position_src_file) and not os.path.exists(depth_by_position_dst_file):
            shutil.copyfile(depth_by_position_src_file, depth_by_position_dst_file)
            logging.info(json.dumps({
                "event_type": "copy_depth_by_position_file_complete",
                "run_id": run_id,
                "plate_number": plate_number,
                "src_file": depth_by_position_src_file,
                "dst_file": depth_by_position_dst_file
            }))

    # ncov-tools-plots/depth-heatmap
    depth_by_position_outdir = os.path.join(config['output_dir'], 'ncov-tools-plots', 'depth-heatmap')
    for plate_number in plate_numbers:
        depth_heatmap_src_file = os.path.join(latest_ncov_tools_output_path, 'by_plate', plate_number, 'plots', run_id + '_' + plate_number + '_amplicon_coverage_heatmap.pdf')
        depth_heatmap_dst_file = os.path.join(depth_by_position_outdir, run_id + '_' + plate_number + '_amplicon_coverage_heatmap.pdf')
        if os.path.exists(depth_heatmap_src_file) and not os.path.exists(depth_heatmap_dst_file):
            shutil.copyfile(depth_heatmap_src_file, depth_heatmap_dst_file)
            logging.info(json.dumps({
                "event_type": "copy_depth_heatmap_file_complete",
                "run_id": run_id,
                "plate_number": plate_number,
                "src_file": depth_heatmap_src_file,
                "dst_file": depth_heatmap_dst_file
            }))

    # ncov-tools-plots/tree-snps
    tree_snps_outdir = os.path.join(config['output_dir'], 'ncov-tools-plots', 'tree-snps')
    for plate_number in plate_numbers:
        tree_snps_src_file = os.path.join(
            latest_ncov_tools_output_path,
            'by_plate',
            plate_number,
            'plots',
            run_id + '_' + plate_number + '_tree_snps.pdf'
        )
        tree_snps_dst_file = os.path.join(
            tree_snps_outdir,
            run_id + '_' + plate_number + '_tree_snps.pdf'
        )
        if os.path.exists(tree_snps_src_file) and not os.path.exists(tree_snps_dst_file):
            shutil.copyfile(tree_snps_src_file, tree_snps_dst_file)
            logging.info(json.dumps({
                "event_type": "copy_tree_snps_file_complete",
                "run_id": run_id,
                "plate_number": plate_number,
                "src_file": tree_snps_src_file,
                "dst_file": tree_snps_dst_file
            }))

    # ncov-tools-qc-sequencing
    qc_sequencing_outdir = os.path.join(config['output_dir'], 'ncov-tools-qc-sequencing', run_id)
    if not os.path.exists(qc_sequencing_outdir):
        os.makedirs(qc_sequencing_outdir)
    for plate_number in plate_numbers:
        amplicon_depth_files_glob = os.path.join(latest_ncov_tools_output_path, 'by_plate', plate_number, 'qc_sequencing', '*.amplicon_depth.bed')
        for amplicon_depth_src_file in glob.glob(amplicon_depth_files_glob):
            library_id = os.path.basename(amplicon_depth_src_file).split('.')[0]
            amplicon_depth_dst_file = os.path.join(
                qc_sequencing_outdir,
                library_id + '_amplicon_depth.json'
            )
            if not os.path.exists(amplicon_depth_dst_file):
                amplicon_depth = parsers.parse_amplicon_depth_bed(amplicon_depth_src_file)
                write_json_atomic(amplicon_depth_dst_file, amplicon_depth)
                logging.info(json.dumps({"event_type": "amplicon_depth_file_complete", "run_id": run_id, "plate_number": plate_number, "library_id": library_id, "src_file": amplicon_depth_src_file, "dst_file": amplicon_depth_dst_file}))
        
    
    # ncov-tools-qc-summary
    qc_summary_outdir = os.path.join(config['output_dir'], 'ncov-tools-summary')
    for plate_number in plate_numbers:
        summary_qc_src_file = os.path.join(
            latest_ncov_tools_output_path,
            'by_plate',
            plate_number,
            'qc_reports',
            run_id + '_' + plate_number + '_summary_qc.tsv'
        )
        summary_qc_dst_file = os.path.join(
            qc_summary_outdir,
            run_id + '_' + plate_number + '_summary_qc.json'
        )
        if os.path.exists(summary_qc_src_file) and not os.path.exists(summary_qc_dst_file):
            ncov_tools_summary_qc = parsers.parse_ncov_tools_summary_qc(summary_qc_src_file)
            write_json_atomic(summary_qc_dst_file, ncov_tools_summary_qc)
            logging.info(json.dumps({"event_type": "ncov-tools_summary_qc_file_complete", "run_id": run_id, "plate_number": plate_number, "src_file": summary_qc_src_file, "dst_file": summary_qc_dst_file}))

    logging.info(json.dumps({"event_type": "collect_outputs_complete"}))
