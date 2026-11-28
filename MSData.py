class CConfig:

    def __init__(self):

        self.path_config = ""
        self.path_input = ""
        self.list_path_input = []
        self.path_output = ""
        self.path_runtime = ""
        self.path_run_json = ""
        self.summary = 0
        self.export_ms = 0
        self.export_mzml = 0
        self.export_mgf = 0
        self.header_only = 0
        self.pasef_level = 0
        self.build_ms_x = 0
        self.workers = 0
        self.export_chunk_size = 1000
        self.mz_decimals = 5
        self.intensity_decimals = 1
        self.centroid = 0


class CRun:

    def __init__(self):

        self.path_input = None
        self.list_path_input = []
        self.path_output = None
        self.path_runtime = None
        self.path_run_json = None
        self.type_input = ""
        self.list_type_input = []
        self.time_start = ""
        self.time_end = ""
        self.list_path_output = []
        self.error = ""


class CDataMzmlSpectrum:

    def __init__(
        self,
        index,
        spectrum_id,
        scan_number,
        ms_level,
        rt_seconds,
        mzs,
        intensities,
        scan_filter,
        precursor_mz,
        isolation_width,
        precursor_ref,
        precursor_scan,
        charge,
        ion_injection_time_milliseconds,
        base_peak_intensity,
        base_peak_mz,
        total_ion_current,
        collision_energy,
        activation_type,
        spectrum_type=None,
    ):

        self.index = index
        self.spectrum_id = spectrum_id
        self.scan_number = scan_number
        self.ms_level = ms_level
        self.rt_seconds = rt_seconds
        self.mzs = mzs
        self.intensities = intensities
        self.scan_filter = scan_filter
        self.precursor_mz = precursor_mz
        self.isolation_width = isolation_width
        self.precursor_ref = precursor_ref
        self.precursor_scan = precursor_scan
        self.charge = charge
        self.ion_injection_time_milliseconds = ion_injection_time_milliseconds
        self.base_peak_intensity = base_peak_intensity
        self.base_peak_mz = base_peak_mz
        self.total_ion_current = total_ion_current
        self.collision_energy = collision_energy
        self.activation_type = activation_type
        self.spectrum_type = spectrum_type


class CDataMsXSpectrum:

    def __init__(
        self,
        scan,
        ms_level,
        rt_seconds,
        precursor_mz,
        mzs,
        intensities,
        isolation_center=None,
        isolation_width=None,
        precursor_scan=None,
        charge=0,
        cycle=-1,
        q_experiment=-1,
        activation_type=None,
        activation_center=None,
        nce=None,
        ion_injection_time=None,
        instrument_type=None,
        vendor_context=None,
    ):

        self.scan = scan
        self.ms_level = ms_level
        self.rt_seconds = rt_seconds
        self.precursor_mz = precursor_mz
        self.mzs = mzs
        self.intensities = intensities
        self.isolation_center = isolation_center
        self.isolation_width = isolation_width
        self.precursor_scan = precursor_scan
        self.charge = charge
        self.cycle = cycle
        self.q_experiment = q_experiment
        self.activation_type = activation_type
        self.activation_center = activation_center
        self.nce = nce
        self.ion_injection_time = ion_injection_time
        self.instrument_type = instrument_type
        self.vendor_context = vendor_context


class CDataThermoReader:

    def __init__(
        self,
        dll_dir=None,
        thermo_fisher=None,
        scan_event_base=None,
        source=None,
        first_scan=0,
        last_scan=0,
        creation_date="",
        comment="",
        instrument_names="",
        ms_order_cache=None,
    ):

        self.dll_dir = dll_dir
        self.thermo_fisher = thermo_fisher
        self.scan_event_base = scan_event_base
        self.source = source
        self.first_scan = first_scan
        self.last_scan = last_scan
        self.creation_date = creation_date
        self.comment = comment
        self.instrument_names = instrument_names
        self.ms_order_cache = {} if ms_order_cache is None else ms_order_cache


class CDataBrukerReader:

    def __init__(
        self,
        reader=None,
        frames=None,
        creation_date="",
        dia_frame_info=None,
        dia_windows=None,
        pasef_frame_msms_info=None,
        global_metadata=None,
        cached_peak_frame_id=None,
        cached_peak_frame_data=None,
    ):

        self.reader = reader
        self.frames = frames
        self.creation_date = creation_date
        self.dia_frame_info = dia_frame_info
        self.dia_windows = dia_windows
        self.pasef_frame_msms_info = pasef_frame_msms_info
        self.global_metadata = global_metadata
        self.cached_peak_frame_id = cached_peak_frame_id
        self.cached_peak_frame_data = cached_peak_frame_data


class CDataMzmlReader:

    def __init__(self):

        self.spectrum_offsets = []
        self.index_list_offset = 0
        self.spectrum_count = 0
        self.max_scan_number = 0
        self.export_plan = []
        self.width = 6
        self.centroid_state = None


class CDataMgfReader:

    def __init__(self):

        self.spectrum_count = 0
        self.max_scan_number = 0
        self.width = 6


class CDataMsPairReader:

    def __init__(self):

        self.spectrum_count = 0
        self.max_scan_number = 0
        self.width = 6


class CDataPParseReader:

    def __init__(self):

        self.input_path = None
        self.artifacts = {}
        self.rows = []
        self.precursors = []
        self.precursors_by_scan = {}
        self.spectrum_count = 0
        self.width = 6
        self.centroid_state = True


class CDataSciexReader:

    def __init__(
        self,
        dll_dir=None,
        sample_index=0,
        provider=None,
        sample_count=0,
        sample=None,
        ms_sample=None,
        experiment_count=0,
        creation_date="",
        instrument_name="",
        details_cache=None,
        ms_order_cache=None,
    ):

        self.dll_dir = dll_dir
        self.sample_index = sample_index
        self.provider = provider
        self.sample_count = sample_count
        self.sample = sample
        self.ms_sample = ms_sample
        self.experiment_count = experiment_count
        self.creation_date = creation_date
        self.instrument_name = instrument_name
        self.details_cache = {} if details_cache is None else details_cache
        self.ms_order_cache = {} if ms_order_cache is None else ms_order_cache


class CDataMsXReader:

    def __init__(self):

        self.capacity = 0
        self.cache_limit = 0
        self.cache_bytes = 0
        self.blocks = None
        self.handle = None
        self.key = None
        self.file_id = None
        self.metadata_value = None
        self.directory = []
        self.entries = []
        self.contexts = []
        self.rt_order = []
        self.rt_values = []
        self.rt_entry_ids = []
        self.rt_ms_levels = []
        self.rt_precursor_mzs = []
        self.rt_isolation_centers = []
        self.rt_isolation_widths = []


class CDataPack:

    def __init__(self):

        self.myCFG = CConfig()
        self.myRUN = CRun()
        self.myTHERMO = CDataThermoReader()
        self.myBRUKER = CDataBrukerReader()
        self.mySCIEX = CDataSciexReader()
        self.myMZML = CDataMzmlReader()
        self.myMGF = CDataMgfReader()
        self.myMSPAIR = CDataMsPairReader()
        self.myPPARSE = CDataPParseReader()
        self.myMSX = CDataMsXReader()
