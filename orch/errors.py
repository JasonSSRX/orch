class OrchError(Exception):
    def __init__(self, code, message, data=None, exit_code=1):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.exit_code = exit_code

    def to_dict(self):
        err = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return {"ok": False, "error": err}
