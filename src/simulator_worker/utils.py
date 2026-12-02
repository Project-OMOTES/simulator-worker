#  Copyright (c) 2023. Deltares
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""utility functions for simulator-worker."""

import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import esdl
import omotes_simulator_core
import pandas as pd
from esdl.profiles.credentials import Credentials
from esdl.profiles.datatableprofilemanager import DataTableProfileManager
from esdl.profiles.profile_utils import create_data_table_profile, save_data_table_profiles_to_database
from omotes_sdk.prefect_util import TimeseriesResource, publish_job_cleanup_resource
from omotes_simulator_core.infrastructure.utils import pyesdl_from_string
from prefect.runtime import flow_run

from simulator_worker.env import EnvSettings


def id_to_esdl_item[T](id: str, energy_system: esdl.EnergySystem, item_type: type[T]) -> T:
    """Finds the esdl item for a given ID. This method currently only supports Assets and Ports.

    Args:
        id: The ID of the asset to find.
        energy_system: The energy system to search in.
        item_type: The expected item type.

    Returns:
        The ESDL item with the given ID and expected type.

    Raises:
        ValueError: If the item does not exist or has an unexpected type.
    """
    item = next((x for x in energy_system.eAllContents() if hasattr(x, "id") and x.id == id), None)
    if item is None:
        raise ValueError(f"{id} does not exist in this energy system")
    if not isinstance(item, item_type):
        raise ValueError("Not an Asset or Port")
    return item


def find_asset_from_port(id: str, energy_system: esdl.EnergySystem) -> esdl.Asset:
    """Finds the esdl asset for a given port id.

    Args:
        id: The ID of the port to find.
        energy_system: The energy system to search in.

    Returns:
        The asset that owns the given port.

    Raises:
        ValueError: If no asset contains the given port ID.
    """
    for asset in energy_system.eAllContents():
        if not isinstance(asset, esdl.Asset):
            continue
        for port in asset.port:
            if port.id == id:
                return asset
    raise ValueError(f"port {id} does not exist in this energy system")


def add_datetime_index(df: pd.DataFrame, starttime: datetime, endtime: datetime, timestep: int) -> pd.DataFrame:
    """Create new datetime column in df based on start and end time range.

    Args:
        df: The dataframe to add the datetime index to.
        starttime: The start time of the datetime index.
        endtime: The end time of the datetime index.
        timestep: The timestep of the datetime index in seconds.

    Returns:
        The dataframe with a datetime index.
    """
    df["datetime"] = pd.date_range(start=starttime, end=endtime, freq=f"{timestep}s", inclusive="left")
    df.set_index("datetime", inplace=True)
    return df


def get_profileQuantityAndUnit(property_name: str) -> esdl.esdl.QuantityAndUnitType | None:
    """Get the profile quantity and unit.

    Args:
        property_name: The name of the property to map.

    Returns:
        The quantity and unit for the given property name, or None if unknown.
    """
    physical_quantity_enum = cast(Any, esdl.PhysicalQuantityEnum)
    unit_enum = cast(Any, esdl.UnitEnum)
    time_unit_enum = cast(Any, esdl.TimeUnitEnum)
    multiplier_enum = cast(Any, esdl.MultiplierEnum)

    if property_name.startswith("mass_flow"):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.FLOW,
            unit=unit_enum.GRAM,
            perTimeUnit=time_unit_enum.SECOND,
            multiplier=multiplier_enum.KILO,
        )
    elif property_name.startswith("pressure"):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.PRESSURE,
            unit=unit_enum.PASCAL,
            multiplier=multiplier_enum.NONE,
        )
    elif property_name.startswith("temperature"):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.TEMPERATURE,
            unit=unit_enum.KELVIN,
            multiplier=multiplier_enum.NONE,
        )
    elif property_name.startswith("volume_flow"):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.FLOW,
            unit=unit_enum.CUBIC_METRE,
            perTimeUnit=time_unit_enum.SECOND,
            multiplier=multiplier_enum.NONE,
        )
    elif property_name.startswith("pressure_loss_per_length"):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.PRESSURE,
            perMultiplier=multiplier_enum.METRE,
            unit=unit_enum.PASCAL,
            multiplier=multiplier_enum.NONE,
        )
    elif property_name.startswith("pressure_loss"):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.PRESSURE,
            unit=unit_enum.PASCAL,
            multiplier=multiplier_enum.NONE,
        )
    elif (
        property_name.startswith("heat_loss")
        or property_name.startswith("heat_supplied")
        or property_name.startswith("heat_demand")
        or property_name.startswith("heat_supply_set_point")
        or property_name.startswith("heat_demand_set_point")
    ):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.POWER,
            unit=unit_enum.WATT,
            multiplier=multiplier_enum.NONE,
        )
    elif property_name.startswith("velocity"):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.SPEED,
            unit=unit_enum.METRE,
            perTimeUnit=time_unit_enum.SECOND,
            multiplier=multiplier_enum.NONE,
        )
    elif property_name.startswith("charge rate") or property_name.startswith("discharge rate"):
        return esdl.esdl.QuantityAndUnitType(
            physicalQuantity=physical_quantity_enum.FLOW,
            unit=unit_enum.GRAM,
            perTimeUnit=time_unit_enum.SECOND,
            multiplier=multiplier_enum.KILO,
        )
    else:
        logging.info(f"Unknown property name: {property_name}")
        return None


def create_output_esdl(input_esdl: str, simulation_result: pd.DataFrame) -> str:
    """Prepare output esdl for simulator-worker.

    Takes an input ESDL string and a dataframe. Generates an updated ESDL
    file with references to the time series stored in the database

    Args:
        input_esdl: The input ESDL file as a string.
        simulation_result: The simulation result as a DataFrame.

    Returns:
        The output ESDL file as a string.

    Raises:
        ValueError: If the configured output profile database type is unsupported.
    """
    esh = pyesdl_from_string(input_esdl)
    input_esdl_uuid = str(esh.energy_system.id)  # store input_esdl UUID
    esh.energy_system.id = str(uuid.uuid4())
    output_uuid = esh.energy_system.id

    input_esdl_name = str(esh.energy_system.name)  # store input_esdl name
    output_esdl_name = input_esdl_name + "_"
    output_esdl_name += flow_run.name if flow_run and flow_run.name else "simulated"
    esh.energy_system.name = output_esdl_name

    logging.info("Input ESDL UUID: %s, name: %s", input_esdl_uuid, input_esdl_name)
    logging.info("Output ESDL UUID: %s, name: %s", output_uuid, output_esdl_name)
    logging.debug(simulation_result.head())

    output_profiles_type = EnvSettings.esdl_output_profiles_type().upper()
    if output_profiles_type not in {"POSTGRESQL", "INFLUXDB"}:
        raise ValueError(f"Unsupported ESDL_OUTPUT_PROFILES_TYPE: {output_profiles_type}")

    db_host = EnvSettings.db_hostname()
    db_port = int(EnvSettings.db_port())
    database_type_enum = cast(Any, esdl.DatabaseTypeEnum)
    profile_type_enum = cast(Any, esdl.ProfileTypeEnum)
    if output_profiles_type == "POSTGRESQL":
        db_type = database_type_enum.POSTGRESQL
        database_name = EnvSettings.pg_db_timeseries()
        schema_name = output_uuid
        cleanup_resource = TimeseriesResource(
            type="postgresql",
            host=db_host,
            port=db_port,
            database=database_name,
            schema_name=schema_name,
        )
    else:
        db_type = database_type_enum.INFLUXDB
        database_name = output_uuid
        schema_name = None
        cleanup_resource = TimeseriesResource(type="influxdb", host=db_host, port=db_port, database=database_name)

    logging.debug("Writing output profiles to %s at %s:%s", output_profiles_type, db_host, db_port)
    publish_job_cleanup_resource(cleanup_resource)

    series_per_asset_id_per_carrier_id: dict[str, dict[str, list[tuple[tuple[str, str], esdl.Port]]]] = {}

    series_name: tuple[str, str]
    for series_name_uncasted, _ in simulation_result.items():
        series_name = cast(tuple[str, str], series_name_uncasted)
        port_id = series_name[0]
        port: esdl.Port = id_to_esdl_item(port_id, esh.energy_system, esdl.Port)
        carrier: esdl.Carrier = port.carrier
        profile_name = series_name[1]
        logging.debug("Output series: %s", series_name)
        asset = find_asset_from_port(port_id, esh.energy_system)
        asset_id = asset.id
        logging.debug("%s:\t\t %s", series_name, cast(Any, asset).port)

        series_per_asset_id_for_carrier = series_per_asset_id_per_carrier_id.setdefault(carrier.id, {})
        series_for_asset_id_for_carrier = series_per_asset_id_for_carrier.setdefault(asset_id, [])
        series_for_asset_id_for_carrier.append((series_name, port))

    datasource = esdl.esdl.DataSource(
        name="Omotes simulator core run",
        id=str(uuid.uuid4()),
        description="This profile is a simulation results obtained with the Omotes simulator core",
        reference="https://simulator-core.readthedocs.io/en/latest/",
        releaseDate=datetime.now(),
        version=omotes_simulator_core.__version__,
        license="GNU GENERAL PUBLIC LICENSE",
        author="Deltares/TNO",
        contactDetails="https://github.com/Project-OMOTES",
    )
    esh.energy_system.energySystemInformation.dataSources = esdl.DataSources(
        id=str(uuid.uuid4()), dataSource=[datasource]
    )

    capabilities = [esdl.Transport, esdl.Conversion, esdl.Consumer, esdl.Producer]
    profile_managers_by_asset: dict[str, list[DataTableProfileManager]] = {}
    for carrier_id in series_per_asset_id_per_carrier_id:
        for asset_id in series_per_asset_id_per_carrier_id[carrier_id]:
            for series_name, port in series_per_asset_id_per_carrier_id[carrier_id][asset_id]:
                profile_name = series_name[1]
                profile_attributes = create_data_table_profile(
                    es=esh.energy_system,
                    database_name=database_name,
                    table_name=carrier_id,
                    column_name=profile_name,
                    start_date=simulation_result.index[0],
                    end_date=simulation_result.index[-1],
                    db_host=db_host,
                    db_port=db_port,
                    filter=f"\"assetId\"='{asset_id}' AND \"portId\"='{port.id}'",
                    schema=schema_name,
                    db_type=db_type,
                    profile_type=profile_type_enum.OUTPUT,
                    quantity_and_unit_type=get_profileQuantityAndUnit(profile_name),
                    data_source=datasource,
                )
                port.profile.append(profile_attributes)
                profile_manager = DataTableProfileManager(profile_attributes)
                profile_manager.profile_header = ["datetime", profile_name]
                profile_manager.profile_data_list = [
                    [index, value] for index, value in simulation_result[series_name].items()
                ]
                profile_managers_by_asset.setdefault(asset_id, []).append(profile_manager)

    for asset_id, profile_managers in profile_managers_by_asset.items():
        asset = id_to_esdl_item(asset_id, esh.energy_system, esdl.Asset)
        maybe_asset_capability = next(
            (capability for capability in capabilities if capability in asset.__class__.__mro__), None
        )
        asset_capability = maybe_asset_capability.__name__ if maybe_asset_capability else "None"
        save_data_table_profiles_to_database(
            profile_managers,
            additional_tags={
                "assetClass": asset.__class__.__name__,
                "assetId": asset_id,
                "assetName": asset.name,
                "capability": asset_capability,
                "simulationRun": output_uuid,
                "simulation_type": "omotes-simulator",
            },
        )
    output_esdl = esh.to_string()
    return output_esdl


def _parse_bool_config(config: dict, key: str, default: bool) -> bool:
    """Read a bool parameter from workflow config, with Protobuf-safe string handling.

    Returns:
        The parsed boolean value.
    """
    value = config.get(key, default)
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("true", "1", "yes")


def _parse_float_config(config: dict, key: str, default: float, warn_msg: str | None = None) -> float:
    """Read a float parameter from workflow config, falling back to default if absent.

    Returns:
        The parsed float value.
    """
    if key not in config:
        if warn_msg:
            logging.warning(warn_msg)
        return default
    value = config[key]
    try:
        return float(value) if isinstance(value, (int, float, str)) else default
    except ValueError, TypeError:
        return default


def _parse_datetime_config(config: dict, key: str) -> datetime:
    """Read a required ISO-format datetime parameter from workflow config.

    Returns:
        The parsed datetime value.

    Raises:
        ValueError: If the key is missing, not a string, or not a valid ISO-format datetime.
    """
    if key not in config:
        raise ValueError(f"workflow_config missing required key '{key}'.")

    value = config[key]
    if not isinstance(value, str):
        raise ValueError(f"workflow_config key '{key}' must be a string, got {type(value).__name__}.")

    normalized = value.strip()
    if normalized.endswith(("Z", "z")):
        normalized = f"{normalized[:-1]}+00:00"
    return datetime.fromisoformat(normalized)


def set_credentials_for_esdl_database() -> None:
    """Set credentials for the ESDL database based on environment variables."""
    db_host = EnvSettings.db_hostname()
    db_port = int(EnvSettings.db_port())
    db_username = EnvSettings.db_username()
    db_password = EnvSettings.db_password()
    Credentials.add_credential(f"{db_host}:{db_port}", db_username, db_password)


def save_debug_esdl(
    simulation_id: uuid.UUID | str, input_esdl: str, output_esdl: str, base_dir: str | Path = "."
) -> Path:
    """Save input and output ESDL files to a debug directory.

    The directory name is `debug_esdl_{simulation_id}` under `base_dir`.
    Raises on I/O failure — callers are responsible for exception handling.

    Returns:
        The path to the directory containing the debug ESDL files.
    """
    debug_dir = Path(base_dir) / f"debug_esdl_{simulation_id}"
    debug_dir.mkdir(parents=True, exist_ok=True)
    (debug_dir / "input.esdl").write_text(input_esdl, encoding="utf-8")
    (debug_dir / "output.esdl").write_text(output_esdl, encoding="utf-8")
    logging.info("Wrote debug ESDL files to %s", debug_dir)
    return debug_dir


if __name__ == "__main__":
    import dotenv

    dotenv.load_dotenv()
    with open(r"./testdata/test1.esdl") as f:
        input_esdl = f.read()

    df = cast(pd.DataFrame, pd.read_pickle(r"./testdata/test1.pkl"))  # noqa: S301
    result_indexed = add_datetime_index(
        df,
        datetime.strptime("2019-01-01T00:00:00", "%Y-%m-%dT%H:%M:%S"),
        datetime.strptime("2019-01-01T10:00:00", "%Y-%m-%dT%H:%M:%S"),
        3600,
    )
    print(f"{df.head()}\nshape={result_indexed.shape}")
    output_esdl = create_output_esdl(input_esdl=input_esdl, simulation_result=result_indexed)
    with open("./testdata/test1_output.esdl", "w") as output_esdl_file:
        output_esdl_file.write(output_esdl)
