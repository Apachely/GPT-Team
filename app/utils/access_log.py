"""Keep bearer download links and query values out of infrastructure logs."""
import logging
import re


class SafeAccessLog(logging.Filter):
    def filter(self,record):
        if isinstance(record.args,tuple) and len(record.args)==5:
            args=list(record.args)
            path=str(args[2]).split("?",1)[0]
            args[2]=re.sub(r"(/redeem/delivery/|/refresh/download/)[^/\s]+",r"\1{token}",path)
            record.args=tuple(args)
        return True


def install():
    logger=logging.getLogger("uvicorn.access")
    if not any(isinstance(item,SafeAccessLog) for item in logger.filters):
        logger.addFilter(SafeAccessLog())
