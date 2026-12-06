import logging
import sys
import time
import traceback
import requests
from config.config import config_logger, load_config
from communication import protocol
from communication.rpc_server import RPCServer
from communication.protocol import (
    EXECUTION_INTERVAL,
    ROUTING_KEY_STM_BUS_ROUTE_UPDATES,
    ROUTING_KEY_STM_TELEMETRY_VALIDATION,
    STM_API_URL,
)
from communication.stm_api import fetch_feed, extract_timestamp, filter_vehicle_entities, flatten_entities
from communication.api_key import redact_key

config_logger("config/logging.conf")


def to_queue_format(_bytes) -> dict:
    return {
        "source": "stm_api_bus_routes_update",
        "time": time.time_ns(),
        "data": _bytes
    }


def flatten_response(data:list[dict]) -> list[dict]:
    return flatten_entities(data)


class DataIngestionService(RPCServer):

    def __init__(self, rabbitmq_config:dict=None, mongodb_config:dict=None, url:str=None, headers:dict=None):
        self.logger = logging.getLogger("DataIngestionService")
        default_config = load_config("config/startup.conf")
        if rabbitmq_config is None:
            self.logger.error("RabbitMQ config value is empty, reverting to default configs.")
            rabbitmq_config = default_config['rabbitmq']

        self.session = requests.Session()
        self.url = STM_API_URL if not url else url
        self.headers = protocol.stm_api_header() if not headers else headers
        super().__init__(**rabbitmq_config)
        self.setup()


    def setup(self):
        self.connect_to_server()
        self.logger.info("RoutingService setup complete.")


    def cleanup(self):
        self.logger.info("RabbitMQ connection cleaning up.")
        session = getattr(self, "session", None)
        if session is not None:
            session.close()
        self.close()


    def extract_timestamp(self, _data:dict) -> int:
        return extract_timestamp(_data)


    def fetch_bus_route_data(self):
        return fetch_feed(
            self.url,
            self.headers,
            timeout=min(10.0, EXECUTION_INTERVAL),
            check_status=True,
            session=getattr(self, "session", None),
        )


    def process_response(self, feed, route_ids:list[int]=None, sort:bool=True, flatten:bool=True) -> list[dict]:
        if not route_ids:
            route_ids = []
        self.logger.info(f"Processing response for bus routes: {route_ids}")

        # Filtering, sorting and flattening are shared with the recorder (communication/stm_api.py)
        data = filter_vehicle_entities(feed, route_ids, sort)

        if flatten:
            data = flatten_response(data)
        self.logger.info("Finished processing response.")
        return data


    def fetch_by_route_id(self, route_id: int) -> list[dict]:
        return self.process_response(self.fetch_bus_route_data(), [route_id])


    def fetch_by_route_ids(self, route_ids: list[int]) -> list[dict]:
        return self.process_response(self.fetch_bus_route_data(), route_ids)


    def fetch_and_update_route(self, execution_interval=None, route_ids:list[int]=None, strict_interval=False) -> None:
        execution_interval = EXECUTION_INTERVAL if execution_interval is None else execution_interval
        try:
            while True:
                start = time.time()
                data = self.process_response(self.fetch_bus_route_data(), route_ids)

                # Publish the same timestamped snapshot to Telemetry Validation and Visualization
                message = to_queue_format(data)
                if self.logger.isEnabledFor(logging.DEBUG):
                    self.logger.debug(f"Message: {data}")
                    self.logger.debug(f"Published to queues: [{ROUTING_KEY_STM_TELEMETRY_VALIDATION}, {ROUTING_KEY_STM_BUS_ROUTE_UPDATES}]")
                self.send_message(ROUTING_KEY_STM_TELEMETRY_VALIDATION, message)
                self.send_message(ROUTING_KEY_STM_BUS_ROUTE_UPDATES, message)

                self.logger.info("Waiting for next execution cycle ...")
                elapsed = time.time() - start

                if elapsed > execution_interval:
                    exec_time = elapsed - execution_interval
                    msg = f"Control step taking {exec_time}s more than specified interval {execution_interval}s. Please specify higher interval."
                    self.logger.error(msg)

                    if strict_interval:
                        raise ValueError(execution_interval)
                else:
                    time.sleep(execution_interval - elapsed)
        except:
            self.cleanup()
            raise


    def ingest(self, execution_interval=None, route_ids:list[int]=None):

        while True:
            try:
                self.fetch_and_update_route(execution_interval, route_ids)
            except KeyboardInterrupt:
                sys.exit(0)

            except Exception as e:
                # e.g. requests.exceptions.InvalidHeader quotes the rejected apiKey header value
                self.logger.error(redact_key(f"The following exception occurred: {e}"))
                traceback.print_tb(e.__traceback__)
                sys.exit(1)


if __name__ == '__main__':
    service = DataIngestionService()
    service.ingest(route_ids = [41, 45, 121])
