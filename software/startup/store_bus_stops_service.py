from pathlib import Path
import time
import zipfile
import pandas as pd
from pymongo import MongoClient, UpdateOne

DATASETS_DIR = Path(__file__).resolve().parents[2] / "datasets"
MONGODB_CONNECTION_STR = "mongodb://log6953fe:log6953fe@localhost:27017"
BUS_ROUTE_TYPE = "3"


def _read_stop_times(datasets_dir: Path) -> pd.DataFrame:
    txt_path = datasets_dir / "stop_times.txt"
    if txt_path.is_file():
        return pd.read_csv(
            txt_path,
            usecols=["trip_id", "stop_id", "stop_sequence"],
            dtype={"trip_id": str, "stop_id": str},
        )
    zip_path = datasets_dir / "stop_times.zip"
    if not zip_path.is_file():
        raise FileNotFoundError(f"Neither {txt_path} nor {zip_path} was found.")
    with zipfile.ZipFile(zip_path) as archive:
        members = [
            info for info in archive.infolist()
            if not info.is_dir() and not info.filename.startswith("__MACOSX/")
            and info.filename.rsplit("/", 1)[-1] == "stop_times.txt"
        ]
        if not members:
            raise FileNotFoundError(f"stop_times.txt not found inside {zip_path}")
        member = min(members, key=lambda info: (info.filename.count("/"), info.filename))
        with archive.open(member) as stream:
            return pd.read_csv(
                stream,
                usecols=["trip_id", "stop_id", "stop_sequence"],
                dtype={"trip_id": str, "stop_id": str},
            )


def _coerce_stop_id(value):
    text = str(value).strip()
    return int(text) if text.isdigit() else text


def build_bus_stop_documents(datasets_dir: Path = DATASETS_DIR) -> list[dict]:
    routes = pd.read_csv(
        datasets_dir / "routes.txt",
        usecols=["route_id", "route_type"],
        dtype={"route_id": str, "route_type": str},
    )
    bus_routes = routes[routes["route_type"].str.strip() == BUS_ROUTE_TYPE]["route_id"].str.strip()
    valid_routes = set(bus_routes[bus_routes.str.isdigit()])
    if not valid_routes:
        return []

    trips = pd.read_csv(
        datasets_dir / "trips.txt",
        usecols=["route_id", "trip_id"],
        dtype={"route_id": str, "trip_id": str},
    )
    trips["route_id"] = trips["route_id"].str.strip()
    trips = trips[trips["route_id"].isin(valid_routes)].drop_duplicates(subset=["trip_id"])
    if trips.empty:
        return []

    stop_times = _read_stop_times(datasets_dir)
    stop_times = stop_times[stop_times["trip_id"].isin(trips["trip_id"])]
    if stop_times.empty:
        return []

    # Pick one representative trip per route (the one with the most stops; tie-break by trip_id) in one vectorized pass
    trip_counts = stop_times.groupby("trip_id", sort=False).size().rename("stop_count").reset_index()
    trip_counts = trip_counts.merge(trips, on="trip_id", how="inner")
    chosen_trips = (
        trip_counts.sort_values(["route_id", "stop_count", "trip_id"], ascending=[True, False, True])
        .drop_duplicates(subset=["route_id"])
    )

    stops = pd.read_csv(
        datasets_dir / "stops.txt",
        usecols=["stop_id", "stop_name", "stop_lat", "stop_lon"],
        dtype={"stop_id": str},
    )
    selected = (
        stop_times[stop_times["trip_id"].isin(chosen_trips["trip_id"])]
        .merge(chosen_trips[["trip_id", "route_id"]], on="trip_id", how="inner")
        .merge(stops, on="stop_id", how="left")
    )
    selected["stop_sequence"] = selected["stop_sequence"].astype(int)
    selected = selected.sort_values(["route_id", "stop_sequence"])

    documents = []
    for route_id, group in selected.groupby("route_id", sort=True):
        stop_rows = [
            {
                "stop_id": _coerce_stop_id(row.stop_id),
                "stop_sequence": int(row.stop_sequence),
                "stop_name": "" if pd.isna(row.stop_name) else str(row.stop_name),
                "latitude": float(row.stop_lat),
                "longitude": float(row.stop_lon),
            }
            for row in group.itertuples(index=False)
            if not (pd.isna(row.stop_lat) or pd.isna(row.stop_lon))
        ]
        if stop_rows:
            documents.append({"route_id": int(route_id), "routes": stop_rows})
    return documents


def load_bus_stops(datasets_dir: Path = DATASETS_DIR, connection_str: str = MONGODB_CONNECTION_STR):
    start_time = time.time()
    documents = build_bus_stop_documents(datasets_dir)
    mongo_client = MongoClient(connection_str)
    try:
        database = mongo_client["log6953fe_db"]
        bus_stops_collection = database["bus_stops"]
        bus_stops_collection.create_index("route_id", unique=True)
        if documents:
            operations = [
                UpdateOne({"route_id": doc["route_id"]}, {"$set": doc}, upsert=True)
                for doc in documents
            ]
            bus_stops_collection.bulk_write(operations, ordered=False)
    finally:
        mongo_client.close()

    print(f"Loading {len(documents)} bus routes took {(time.time() - start_time):.4f} seconds")


if __name__ == '__main__':
    load_bus_stops()
