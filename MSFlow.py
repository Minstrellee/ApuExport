from MSData import CDataPack
from MSTask import (
    CTaskCheck,
    CTaskExportD,
    CTaskExportMgf,
    CTaskExportMSX,
    CTaskExportMsPair,
    CTaskExportMzml,
    CTaskExportPParse,
    CTaskExportRaw,
    CTaskExportWiff,
    CTaskReceipt,
)


class CFlowThermoRaw:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def run(self):

        taskReceipt = CTaskReceipt(self.dp)
        try:
            taskCheck = CTaskCheck(self.dp)
            taskCheck.work()

            taskExport = CTaskExportRaw(self.dp)
            taskExport.work()
        except Exception as error:
            taskReceipt.work(error)
            raise

        taskReceipt.work()
        return 0


class CFlowBrukerD:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def run(self):

        taskReceipt = CTaskReceipt(self.dp)
        try:
            taskCheck = CTaskCheck(self.dp)
            taskCheck.work()

            taskExport = CTaskExportD(self.dp)
            taskExport.work()
        except Exception as error:
            taskReceipt.work(error)
            raise

        taskReceipt.work()
        return 0


class CFlowSciexWiff:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def run(self):

        taskReceipt = CTaskReceipt(self.dp)
        try:
            taskCheck = CTaskCheck(self.dp)
            taskCheck.work()

            taskExport = CTaskExportWiff(self.dp)
            taskExport.work()
        except Exception as error:
            taskReceipt.work(error)
            raise

        taskReceipt.work()
        return 0


class CFlowMzml:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def run(self):

        taskReceipt = CTaskReceipt(self.dp)
        try:
            taskCheck = CTaskCheck(self.dp)
            taskCheck.work()

            taskExport = CTaskExportMzml(self.dp)
            taskExport.work()
        except Exception as error:
            taskReceipt.work(error)
            raise

        taskReceipt.work()
        return 0


class CFlowMgf:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def run(self):

        taskReceipt = CTaskReceipt(self.dp)
        try:
            taskCheck = CTaskCheck(self.dp)
            taskCheck.work()

            taskExport = CTaskExportMgf(self.dp)
            taskExport.work()
        except Exception as error:
            taskReceipt.work(error)
            raise

        taskReceipt.work()
        return 0


class CFlowMsPair:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def run(self):

        taskReceipt = CTaskReceipt(self.dp)
        try:
            taskCheck = CTaskCheck(self.dp)
            taskCheck.work()

            taskExport = CTaskExportMsPair(self.dp)
            taskExport.work()
        except Exception as error:
            taskReceipt.work(error)
            raise

        taskReceipt.work()
        return 0


class CFlowPParse:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def run(self):
        taskReceipt = CTaskReceipt(self.dp)
        try:
            CTaskCheck(self.dp).work()
            CTaskExportPParse(self.dp).work()
        except Exception as error:
            taskReceipt.work(error)
            raise
        taskReceipt.work()
        return 0


class CFlowMSX:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def run(self):
        taskReceipt = CTaskReceipt(self.dp)
        try:
            CTaskCheck(self.dp).work()
            CTaskExportMSX(self.dp).work()
        except Exception as error:
            taskReceipt.work(error)
            raise
        taskReceipt.work()
        return 0
