class AioRequestError(Exception):
    def __init__(self, code, details, metadata):
        super().__init__(code, details)
        self.code, self.details, self.metadata = code, details, metadata
