from .schemas import CandleInterval


class AsyncClient:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Заглушка SDK не умеет подключаться к брокеру")
