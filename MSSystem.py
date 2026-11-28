

SOFTWARE_NAME = "ApuExport"
SOFTWARE_VERSION = "202609"
ENTRYPOINT_NAME = "ApuExport.py"
TIME_EXPIRATION = {'Year': 2026, 'Month': 12, 'Day': 31}

# 共享目录和环境变量名称。路径查找由 MSTool 实现；此处只定义布局使用的名称。
PATH_DIR_LIB = "lib"
PATH_DIR_INTERNAL = "_internal"
PATH_DIR_APUX = "ApuX"
PATH_DIR_RUNTIME = "runtime"
PATH_DIR_TOOL_RUNTIME = "ApuExport"
IO_FILENAME_STORAGE_KEY = "apux-storage.key"
IO_FILENAME_APU_EXPORT_EXE = "ApuExport.exe"
ENV_STORAGE_KEY = "APUX_STORAGE_KEY"
ENV_STORAGE_KEY_FILE = "APUX_STORAGE_KEY_FILE"

# 输入与输出的扩展名集中定义，读取器、导出器和回执使用同一套名称。
IO_SUFFIX_RAW = ".raw"
IO_SUFFIX_BRUKER = ".d"
IO_SUFFIX_WIFF = ".wiff"
IO_SUFFIX_MZML = ".mzML"
IO_SUFFIX_MS1 = ".ms1"
IO_SUFFIX_MS2 = ".ms2"
IO_SUFFIX_MGF = ".mgf"
IO_SUFFIX_MS_X = ".ms.x"
IO_SUFFIX_SUMMARY_TEXT = ".summary.txt"
IO_SUFFIX_SUMMARY_JSON = ".summary.json"
IO_SUFFIX_JSON = ".json"
IO_SUFFIX_TXT = ".txt"
IO_FILENAME_RUN_JSON = "run.json"
IO_FILENAME_CONFIG = "ApuExport_cfg.txt"
# TXT 配置 [parameters] 段允许使用的键名；用于检查键名拼写和支持范围。
CONFIG_PARAMETER_KEYS = {
    "summary", "exportMs", "exportMzml", "exportMgf", "headerOnly",
    "pasefLevel", "buildMsX", "centroid", "workers",
    "exportChunkSize", "mzDecimals", "intensityDecimals",
}
IO_INPUT_SUFFIXES = (IO_SUFFIX_RAW, IO_SUFFIX_BRUKER, IO_SUFFIX_WIFF, IO_SUFFIX_MZML, IO_SUFFIX_MGF, IO_SUFFIX_MS1, IO_SUFFIX_MS2, IO_SUFFIX_MS_X)
IO_OUTPUT_SUFFIXES = (IO_SUFFIX_MS1, IO_SUFFIX_MS2, IO_SUFFIX_MZML, IO_SUFFIX_MGF, IO_SUFFIX_MS_X, IO_SUFFIX_SUMMARY_TEXT, IO_SUFFIX_SUMMARY_JSON)
MASS_PROTON = 1.00727645224
D_MOBILITY_DECIMALS = 3

# 导出默认参数。工作进程数为 0 时自动选择，并限制在此上限内，
# 避免进程启动和磁盘读写争用过多资源。
DEFAULT_AUTO_WORKER_CAP = 16
# .ms.x 同时进行厂商读取、量化、压缩和加密；过多 Reader 会放大 I/O 与 SDK 争用。
DEFAULT_MS_X_WORKER_CAP = 2
DEFAULT_EXPORT_CHUNK_SIZE = 1000

SCIEX_DLLS = (
    "Sciex.Data.SimpleTypes.dll", "Sciex.Data.XYData.dll", "Sciex.FMan.dll", "Sciex.Wiff.dll",
    "Sciex.Clearcore.FMan.dll", "Clearcore2.Utility.dll", "Clearcore2.Compression.dll",
    "Clearcore2.StructuredStorage.dll", "Clearcore2.RawXYProcessing.dll",
    "Clearcore2.InternalRawXYProcessing.dll", "Clearcore2.Domain.Acquisition.dll",
    "Clearcore2.Data.CommonInterfaces.dll", "Clearcore2.Data.dll", "Clearcore2.Data.WiffReader.dll",
    "Clearcore2.Data.Wiff2.dll", "Clearcore2.Data.AnalystDataProvider.dll",
)

D_GLOBAL_METADATA_KEYS = (
    "SchemaType", "SchemaVersionMajor", "SchemaVersionMinor", "ClosedProperly", "AcquisitionSoftwareVendor",
    "AcquisitionSoftware", "AcquisitionSoftwareVersion", "AcquisitionFirmwareVersion", "InstrumentVendor",
    "InstrumentName", "InstrumentFamily", "InstrumentRevision", "InstrumentSourceType", "InstrumentSerialNumber",
    "OperatorName", "Description", "SampleName", "MethodName", "AcquisitionDateTime", "MzAcqRangeLower",
    "MzAcqRangeUpper", "OneOverK0AcqRangeLower", "OneOverK0AcqRangeUpper", "TimsCompressionType",
    "MaxNumPeaksPerScan", "DenoisingEnabled", "PeakWidthEstimateValue", "PeakWidthEstimateType",
    "PeakListIndexScaleFactor", "DigitizerType", "DigitizerSerialNumber", "DigitizerFullScale",
)

D_FRAME_SUMMARY_KEYS = (
    "Id", "Time", "Polarity", "ScanMode", "MsMsType", "TimsId", "MaxIntensity", "SummedIntensities",
    "NumScans", "NumPeaks", "PropertyGroup", "AccumulationTime", "RampTime", "Pressure", "Denoised",
)

D_METHOD_PARAMETER_KEYS = {
    "Mode_IonPolarity", "Mode_ScanBegin", "Mode_ScanEnd", "Mode_ScanMode", "Source_Type", "Source_EnableESI",
    "Source_CapillarySetValue", "Source_EndPlateOffsetSetValue", "Source_NebulizerSetValue", "Source_DryGasSetValue",
    "Source_DryHeaterSetValue", "Source_SheathGasFlowSetValue", "IMS_RampOn", "IMS_Cycle_TransferTime",
    "IMS_Cycle_PurgeLength", "IMS_Cycle_PurgeTransferDelay", "IMS_Service_RampTime", "IMS_Service_AccumulationTime",
    "IMS_CalibrationTransitTime", "IMS_imeX_Active", "IMS_imeX_Mode", "IMS_imeX_AccumulationTime",
    "IMS_imeX_RampEndForAccumulationCalculation", "Ims_Stepping_Active", "IMS_ATS_Active", "IMS_SplitScan_Active",
    "MSMS_Pasef_NumRampsPerCycle", "MSMS_Pasef_CycleOverlap", "MSMS_Pasef_MsRepetitions",
    "MSMS_Pasef_Scheduler_SwitchingTime", "MSMS_Pasef_Scheduler_MeasuringTime", "MSMS_Pasef_Scheduler_TargetIntensity",
    "MSMS_Pasef_IntensityThreshold", "MSMS_Pasef_AllowedCharge_Minimum", "MSMS_Pasef_AllowedCharge_Maximum",
    "MSMS_Pasef_MobilogramGridMzWidth", "MSMS_Pasef_MobilogramGridMzOverlap", "MSMS_Pasef_ExclusionActive",
    "MSMS_Pasef_ExclusionReleaseTime", "Quadrupole_IsolationMass_Set", "Quadrupole_IsolationResolution_Set",
    "Quadrupole_IonEnergy_Offset_Set", "Quadrupole_Smart_IonEnergy_Switch", "MSMS_AcquisitionControl_Switch_Active",
    "MSMS_AcquisitionControl_Dynamic_Active", "MSMS_AcquisitionControl_Fix_SpectraRate",
    "MSMS_AcquisitionControl_Fix_SampleTime", "MSMS_AcquisitionControl_TargetIntensity",
    "SpectraAcquisition_DenoisingFilterActive", "SpectraAcquisition_Dia_Pasef_DenoisingFilterActive",
}

# 算法与文件容器共用常量。Function 层直接使用这里的定义，避免重复维护协议参数。
# WIFF 轮廓谱质心化：按 10 Da 的 m/z 分段复用 10 ppm 间距阈值。
WIFF_CENTROID_GAP_PPM = 10.0
WIFF_CENTROID_GAP_BIN_SIZE_DA = 10.0
MS_X_BYTES_MAGIC = b"APUXMSX1"
# .ms.x 只写 v5；文件头、数据块和尾部索引必须使用同一版本常量。
MS_X_FORMAT_VERSION = 5
MS_X_V5_MAGIC_FOOTER = b"MSXF"
MS_X_V5_PAYLOAD_BLOCK = 1
MS_X_V5_PAYLOAD_FOOTER = 2
MS_X_V5_UINT32_MISSING = 0xFFFFFFFF
MS_X_TARGET_PLAINTEXT_BYTES = 16 * 1024 * 1024
MS_X_V5_READER_CACHE_BYTES = 128 * 1024 * 1024




