import datetime
from pathlib import Path

from MSData import CDataPack
from MSFunction import CFunctionConfig
from MSLogging import logGetError, logSetPath, logToUser
from MSOperator import op_init_run, op_input_kind, op_resolve_run_paths
from MSSystem import IO_FILENAME_CONFIG, SOFTWARE_NAME, SOFTWARE_VERSION, TIME_EXPIRATION
from MSFlow import CFlowBrukerD, CFlowMgf, CFlowMSX, CFlowMsPair, CFlowMzml, CFlowPParse, CFlowSciexWiff, CFlowThermoRaw


class CStaff:
    def __init__(self, argv):

        self.dp = CDataPack()
        self.argv = argv

    def start(self):

        op_init_run(self.dp)
        date_start = datetime.datetime.now()
        logToUser(
            f"<Run> {SOFTWARE_NAME} version {SOFTWARE_VERSION}. "
            f"Run started at {date_start:%Y-%m-%d %H:%M:%S}."
        )
        if not self.argv:
            path_config = Path.cwd() / IO_FILENAME_CONFIG
            try:
                CFunctionConfig().config2file(str(path_config), self.dp.myCFG)
                logToUser(f"<Run> Configuration template created: {path_config.resolve()}")
                logToUser("<Run> Edit the input paths and export parameters, then run ApuExport.exe with this file.")
            except FileExistsError:
                logToUser(f"<Run> Configuration file already exists: {path_config.resolve()}")
                logToUser("<Run> Edit the existing file and run ApuExport.exe with its path.")
            except OSError as error:
                logGetError(f"<Run> Cannot create configuration file: {error}")
            logToUser(f"<Run> Configuration setup finished at {datetime.datetime.now():%Y-%m-%d %H:%M:%S}.")
            return 0
        self.__captainReadConfig()
        self.__captainCheckTime()
        result = self.__captainRunFlow()
        logToUser(f"<Run> Export completed at {datetime.datetime.now():%Y-%m-%d %H:%M:%S}.")
        return result

    def __captainReadConfig(self):

        # 独立运行和 ApuX 分别用位置参数和 --config 指定配置文件。
        functionConfig = CFunctionConfig()
        try:
            if len(self.argv) == 1 and not self.argv[0].startswith("-"):
                functionConfig.file2config(self.argv[0], self.dp.myCFG)
            elif len(self.argv) == 2 and self.argv[0] == "--config":
                functionConfig.file2config(self.argv[1], self.dp.myCFG)
            else:
                functionConfig.command2config(self.argv, self.dp.myCFG)
        except (OSError, RuntimeError, ValueError) as error:
            logGetError(f"<Run> {error}")

        path_config = self.dp.myCFG.path_config
        path_log = Path(path_config).with_name("ApuExport.log") if path_config else Path.cwd() / "ApuExport.log"
        logSetPath(path_log)

    def __captainCheckTime(self):

        date_now = datetime.datetime.now()
        date_dead = datetime.datetime(
            TIME_EXPIRATION["Year"],
            TIME_EXPIRATION["Month"],
            TIME_EXPIRATION["Day"],
            23, 59, 59,
        )
        if date_now > date_dead:
            logGetError(f"<Run> Build expired on {date_dead:%Y-%m-%d}.")

    def __captainRunFlow(self):

        # 根据检查得到的输入类型，启动对应的 Flow。
        op_resolve_run_paths(self.dp)
        self.dp.myRUN.type_input = op_input_kind(self.dp.myRUN.path_input)
        input_type = self.dp.myRUN.type_input
        if input_type == "raw":
            flow = CFlowThermoRaw(self.dp)
        elif input_type == "msx":
            flow = CFlowMSX(self.dp)
        elif input_type == "pparse":
            flow = CFlowPParse(self.dp)
        elif input_type == "d":
            flow = CFlowBrukerD(self.dp)
        elif input_type == "wiff":
            flow = CFlowSciexWiff(self.dp)
        elif input_type == "mzml":
            flow = CFlowMzml(self.dp)
        elif input_type == "mgf":
            flow = CFlowMgf(self.dp)
        elif input_type == "ms_pair":
            flow = CFlowMsPair(self.dp)
        else:
            logGetError(f"<Run> Unsupported input type: {input_type}")
        return flow.run()
