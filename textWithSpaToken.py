"""Download a small text sample using an LRLL API access token in tokens.json."""

import logging
from pathlib import Path

from ddplrll_reader import DdplrllDatasetClient, Settings, preview_jsonld, print_token_user


# Set this to the API base URL used by the SPA.
API_BASE_URL = "https://lrldtmetadataqa.worldbank.org/"
OUTPUT_DIR = "./output/text"

def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = Settings(
    api_base_url=API_BASE_URL,
    output_dir=OUTPUT_DIR,
    verify_ssl=False,
)
    if not settings.auth_token:
        raise SystemExit('Paste the LRLL API access token into tokens.json as {"access_token": "..."}.')

    print(f"Token loaded", flush=True)
    print_token_user(settings.auth_token)
    path = DdplrllDatasetClient(settings).run(
        media_type="Text",
        keyword="malaria",
        # Text files only have themes once a tagger has submitted them, so a theme filter
        # (e.g. theme="Health") can match few or no text files.
        # author="John Banda",
        limit=10,
        output_dir=OUTPUT_DIR,
        download=True,
    )
    print(f"Text JSON-LD saved to: {path}")
    preview_jsonld(path)


if __name__ == "__main__":
    main()
