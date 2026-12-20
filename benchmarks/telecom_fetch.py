"""Fetch only the pinned public files required by the offline Telecom experiment."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import time
from urllib.request import urlopen


COMMIT = "9daa383b5fe51615248e320759c86a9e100ba5fa"
BASE = f"https://raw.githubusercontent.com/sierra-research/tau2-bench/{COMMIT}/"
TASKS = "data/tau2/multilingual/en/telecom_tasks_en.json"
DOMAIN = "src/tau2/domains/telecom/"
FILES = {
    "LICENSE": "f0323a32227c1327820da33d2fb9d3338a27ac84",
    TASKS: "bd047b51ce4629b7393c267de886ec2049937826",
    "data/tau2/domains/telecom/db.toml": "6c8a639d85896a049a5daf87332107a840a55aac",
    "data/tau2/domains/telecom/user_db.toml": "1def9a98eabf1d4a5fc95a67387ec294f56196d8",
    DOMAIN + "data_model.py": "54e95d47c9e73da268bc7ac4d7969d4f8a03f013",
    DOMAIN + "environment.py": "0acd01b734f7a750da6fe2c0472d4a1b8f3f1ade",
    DOMAIN + "region.py": "c3b23d976e99d0e27f04dba7de8b659554712f51",
    DOMAIN + "tools.py": "8fd853313a297568d0ea7380aeaf53ee63d01fda",
    DOMAIN + "user_data_model.py": "78288cfc3f27cef39b4f7016d6b4646480338ecf",
    DOMAIN + "user_tools.py": "f69c60dbf7b9edfd5b59c64682c26f5ff9b42071",
    DOMAIN + "utils.py": "15ddf884b4592f290c3a7ab5396398956c45582e",
    "src/tau2/environment/db.py": "5a4122a575449d2e8f531399f77391a237b6d958",
    "src/tau2/environment/environment.py": "dcb6b5a6a62190b77b7e2504d72eccd91fa113be",
    "src/tau2/environment/toolkit.py": "b6ccc92f4b4d7d692a7b7db10197ce3630fadaae",
    "src/tau2/utils/pydantic_utils.py": "adc02cb8db38d1b55340ead43207f3ff0ecf7c76",
    "src/tau2/utils/text_match.py": "eb4e6055cbeedb0bea9347993e9cb73df52fd2af",
}


def verify(name, data):
    blob = b"blob %d\0" % len(data) + data
    if hashlib.sha1(blob).hexdigest() != FILES[name]:
        raise ValueError(f"Git blob ID mismatch for {name}")


def fetch(root):
    def get(name):
        path = root / name
        if path.exists():
            verify(name, path.read_bytes())
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(3):
            try:
                with urlopen(BASE + name, timeout=30) as response:
                    data = response.read(1024 * 1024)
                verify(name, data)
                path.write_bytes(data)
                return
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(attempt + 1)

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(get, FILES))
    print(f"Checked {len(FILES)} files at {COMMIT}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    fetch(parser.parse_args().root)
