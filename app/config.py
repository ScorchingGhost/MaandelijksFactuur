from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


CONFIG_PATH = Path(__file__).with_name("config.json")


@dataclass(frozen=True)
class AppConfig:
    database_host: str
    database_port: int
    database_name: str
    database_user: str
    seller_name: str
    seller_address: str
    seller_kvk: str
    seller_vat_id: str
    seller_iban: str
    payment_terms: str
    reminder_interval_seconds: int
    database_retry_seconds: int
    data_directory: Path | None


def load_config(path: Path = CONFIG_PATH) -> AppConfig:
    try:
        with path.open(encoding="utf-8") as config_file:
            data: Any = json.load(config_file)
    except FileNotFoundError:   
        data = {}
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON in configuration file: {path}") from error

    if not isinstance(data, dict):
        raise ValueError("Configuration file must contain a JSON object.")

    database = data.get("database", {})
    seller = data.get("seller", {})
    background = data.get("background", {})
    if (
        not isinstance(database, dict)
        or not isinstance(seller, dict)
        or not isinstance(background, dict)
    ):
        raise ValueError("Configuration sections must be JSON objects.")

    def string_value(section: dict[str, Any], key: str, default: str) -> str:
        value = section.get(key, default)
        if not isinstance(value, str):
            raise ValueError(f"Configuration value '{key}' must be text.")
        return value

    def positive_integer(section: dict[str, Any], key: str, default: int) -> int:
        value = section.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"Configuration value '{key}' must be a positive integer.")
        return value

    configured_data_directory = string_value(data, "data_directory", "").strip()
    data_directory = (
        Path(configured_data_directory).expanduser()
        if configured_data_directory
        else None
    )
    if data_directory is not None and not data_directory.is_absolute(): 
        data_directory = path.parent / data_directory

    return AppConfig(
        database_host=string_value(database, "host", "127.0.0.1"),
        database_port=positive_integer(database, "port", 3306),
        database_name=string_value(database, "name", ""),
        database_user=string_value(database, "user", ""),
        seller_name=string_value(seller, "name", ""),
        seller_address=string_value(seller, "address", ""),
        seller_kvk=string_value(seller, "kvk", ""),
        seller_vat_id=string_value(seller, "vat_id", ""),
        seller_iban=string_value(seller, "iban", ""),
        payment_terms=string_value(
            seller, "payment_terms", "Gelieve binnen 30 dagen te betalen."
        ),
        reminder_interval_seconds=positive_integer(
            background, "reminder_interval_seconds", 30 * 60
        ),
        database_retry_seconds=positive_integer(
            background, "database_retry_seconds", 60
        ),
        data_directory=data_directory,
    )


CONFIG = load_config()
