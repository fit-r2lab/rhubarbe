"""
the class that model a relay box
the entry point for acquiring temperatures
"""

# pylint: disable=fixme, unspecified-encoding

import sys
from math import nan
from dataclasses import dataclass
from pathlib import Path
import asyncio

import pandas as pd

from importlib import resources
from dataclass_wizard import YAMLWizard
import asyncssh

from .config import Config
from .logger import logger

VERBOSE = False
# VERBOSE = True

# pylint: disable=missing-function-docstring, missing-class-docstring
def verbose(*args, **kwds):
    if not VERBOSE:
        return
    print(*args, **kwds)



@dataclass
class Relay:

    host: str
    # IP: str                                     # pylint: disable=invalid-name

    async def get_temperature(self):
        async with asyncssh.connect(self.host) as conn:
            result = await conn.run('/usr/bin/vcgencmd measure_temp', check=True)
        raw1 = result.stdout
        raw2 = raw1.split('=')[1]
        raw3 = raw2.split("'")[0]
        return float(raw3)


    def store_current_temperature(self, temperature):
        now = (
            pd.Timestamp.utcnow()
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00","Z")
        )
        # temperature = asyncio.run(self.get_temperature())
        folder = Path(Config().value('testbed', 'relays_database_folder'))
        if not folder.is_dir():
            print(f"Creating folder {folder}")
            folder.mkdir(parents=True, exist_ok=True)
        with (folder / "temperatures.csv").open('a') as writer:
            print(f"{now},{self.host},{temperature}", file=writer)


@dataclass
class InventoryRelays(YAMLWizard):

    relays: list[Relay]

    @staticmethod
    def load() -> "InventoryRelays":
        the_config = Config()
        yaml_path = the_config.value('testbed', 'inventory_relays_path')
        try:
            with open(yaml_path) as feed:
                return InventoryRelays.from_yaml(feed.read())
        except FileNotFoundError:
            # not all deployments have relays
            logger.warning(f"file not found {yaml_path}")
            return InventoryRelays([])
        except KeyError as exc:
            print(f"something wrong in config file {yaml_path}, {exc}")
            raise


    def get_temperatures(self, *, mode):
        """
        mode is expected to be either 'print' or 'save'
        """
        async def run_all():
            # one unreachable relay must not discard the other readings
            return await asyncio.gather(
                *(relay.get_temperature() for relay in self.relays),
                return_exceptions=True,
            )

        results = asyncio.run(run_all())
        for relay, result in zip(self.relays, results):
            if isinstance(result, BaseException):
                message = (f"could not get temperature of {relay.host}: "
                           f"{result!r}")
                logger.warning(message)
                # the logger only writes to a file; this one reaches journalctl
                print(message, file=sys.stderr)
                continue
            match mode:
                case 'print':
                    print(f"{relay} has temperature {result:.2f}C")
                case 'store':
                    relay.store_current_temperature(result)

    def __iter__(self):
        return iter(self.relays)
    def __len__(self):
        return len(self.relays)

    def load_past_data(self, *, duration=None, resample_period=None):
        folder = Path(Config().value('testbed', 'relays_database_folder'))
        df = pd.read_csv(
            folder / "temperatures.csv",
            names=["timestamp", "relay", "temperature"])
        df['timestamp'] = pd.to_datetime(df['timestamp'], format="ISO8601")
        df.set_index('timestamp', inplace=True)
        if duration is not None:
            duration = pd.Timedelta(duration)
            time_threshold = pd.to_datetime(pd.Timestamp.utcnow()) - duration
            df = df[df.index >= time_threshold]
        # always resample: the empty buckets come out as NaN, so that plots
        # break during outages instead of drawing a line across them
        # the default must match the period of relaystemperatures.timer
        df = df.groupby('relay').resample(resample_period or '15min').mean()
        return df
