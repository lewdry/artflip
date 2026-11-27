#!/usr/bin/env python3
# =============================================================================
# autochicfetch.py — Art Institute of Chicago collection fetcher
# =============================================================================
# Built against the ARTIC public API (api.artic.edu/api/v1).
#
#   Search endpoint  https://api.artic.edu/api/v1/artworks/search
#     - Elasticsearch-backed; queries sent as POST with JSON body
#     - Filters built as `bool.must` DSL clauses: is_public_domain, image_id
#       presence (exists), is_on_view, and classification_titles (match)
#     - Paginated via `pagination.current_page` / `pagination.total_pages`;
#       capped at MAX_SEARCH_PAGES pages or MAX_SEARCH_RESULTS_CAP total IDs
#
#   Per-object metadata  https://api.artic.edu/api/v1/artworks/{id}
#     - Only required fields fetched (see `fields` list in fetch_artwork_metadata)
#     - `config` field requested alongside artwork data to extract the
#       dynamic IIIF base URL (`config.iiif_url`)
#     - Artist cleaned from `artist_display` (first line, parenthetical stripped)
#
#   Image  IIIF protocol via the dynamic base URL returned by the API
#     {iiif_url}/{image_id}/full/843,/0/default.jpg
#     - Uses the documented AIC-User-Agent header when calling the API and IIIF
#     - IIIF base URL falls back to https://www.artic.edu/iiif/2 if not present
#
#   ID format  numeric integers; stored as strings in artworkids.json.
#
#   Paths  anchored to repo root via Path(__file__).parent.parent so the
#          script can be run from any working directory.
# =============================================================================

import requests
import json
import time
from pathlib import Path
from typing import List, Dict, Optional, Set
from datetime import datetime
from PIL import Image, ImageFilter

# ============================================================================
# CONFIGURATION
# ============================================================================

MAX_NEW_ARTWORKS = 10
RATE_LIMIT_DELAY = 2.0  # seconds between API calls

# Documented ARTIC API header
HEADERS = {
    'AIC-User-Agent': 'artflip (mailto:hello@artflip.me)',
}

# Search parameters for Elasticsearch filtering
SEARCH_PARAMS = {
    'q': None,
    'isPublicDomain': True,
    'hasImages': True,
    'isOnView': True,
    'classification_filter': {
        "type": "match",          
        "value": ["painting"]     
    },
}

# File paths
ARTWORKIDS_FILE = Path(__file__).parent.parent / "public/artworkids.json"
METADATA_OUTPUT_DIR = Path(__file__).parent.parent / "public/metadata"
IMAGES_OUTPUT_DIR = Path(__file__).parent.parent / "public/images"
THUMBS_DIR        = Path(__file__).parent.parent / "public/thumbs"
DONTFETCH_FILE = Path(__file__).parent / "chicdontfetch.json"
TEMP_NEWIDS_FILE = Path(__file__).parent.parent / "public/artworkids.json"

# Pagination/search caps
SEARCH_PAGE_LIMIT = 100     
MAX_SEARCH_RESULTS_CAP = 10000
MAX_SEARCH_PAGES = MAX_SEARCH_RESULTS_CAP // SEARCH_PAGE_LIMIT

# ============================================================================
# ARTIC API endpoints
# ============================================================================
API_BASE = "https://api.artic.edu/api/v1"
SEARCH_ENDPOINT = f"{API_BASE}/artworks/search"
ARTWORK_ENDPOINT = f"{API_BASE}/artworks"

# ============================================================================
# Downloader class
# ============================================================================

def generate_thumbnail(src_path: Path, thumb_stem: str) -> None:
    """Generate a 100×100 WebP thumbnail for the grid view."""
    try:
        with Image.open(src_path) as img:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            w, h = img.size
            min_dim = min(w, h)
            left = (w - min_dim) // 2
            top = (h - min_dim) // 2
            img = img.crop((left, top, left + min_dim, top + min_dim))
            img = img.resize((100, 100), Image.LANCZOS)
            img = img.filter(ImageFilter.UnsharpMask(radius=0.3, percent=150, threshold=3))
            img.save(THUMBS_DIR / f"{thumb_stem}.webp", 'WEBP', quality=60, method=6)
    except Exception as e:
        print(f"  ⚠ Thumbnail generation failed for {thumb_stem}: {e}")


class ChicDownloader:
    def __init__(self):
        self.existing_ids: Set[str] = set()
        self.blacklist_ids: Set[str] = set()
        self.downloaded_count = 0
        self.failed_downloads = []
        self.successful_downloads = []
        self.newly_blacklisted = []

        METADATA_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        IMAGES_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        THUMBS_DIR.mkdir(parents=True, exist_ok=True)

    # ---------- File loaders ----------
    def load_existing_ids(self) -> Set[str]:
        try:
            if ARTWORKIDS_FILE.exists():
                with open(ARTWORKIDS_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    return {str(i) for i in data if str(i).isdigit()}
            else:
                return set()
        except Exception:
            return set()

    def load_blacklist(self) -> Set[str]:
        try:
            if DONTFETCH_FILE.exists():
                with open(DONTFETCH_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    return {str(i) for i in data if str(i).isdigit()}
            else:
                return set()
        except Exception:
            return set()

    def add_to_blacklist(self, object_id: int, reason: str = ""):
        try:
            if DONTFETCH_FILE.exists():
                with open(DONTFETCH_FILE, 'r', encoding='utf-8') as f:
                    try:
                        current = json.load(f)
                    except Exception:
                        current = []
            else:
                current = []

            id_str = str(object_id)
            if id_str not in current:
                current.append(id_str)
                try:
                    current_sorted = sorted(current, key=lambda x: int(x))
                except Exception:
                    current_sorted = sorted(current)
                with open(DONTFETCH_FILE, 'w', encoding='utf-8') as f:
                    json.dump(current_sorted, f, indent=2)
                self.newly_blacklisted.append({'objectID': object_id, 'reason': reason})
                return True
            return False
        except Exception:
            return False

    # ---------- Search / compare ----------
    def build_search_params(self, page: int = 1) -> Dict:
        """Construct parameters for the ARTIC search endpoint with Elasticsearch filtering"""
        params = {
            "limit": SEARCH_PAGE_LIMIT,
            "page": page,
            "fields": "id",
        }
        
        query_filters = []
        
        if SEARCH_PARAMS.get('isPublicDomain') is not None:
            query_filters.append({"term": {"is_public_domain": SEARCH_PARAMS.get('isPublicDomain')}})
        
        if SEARCH_PARAMS.get('hasImages'):
            query_filters.append({"exists": {"field": "image_id"}})
        
        if SEARCH_PARAMS.get('isOnView') is not None:
            query_filters.append({"term": {"is_on_view": SEARCH_PARAMS.get('isOnView')}})

        classification_filter = SEARCH_PARAMS.get('classification_filter')
        if classification_filter:
            query_type = classification_filter.get("type", "match")
            query_value = classification_filter.get("value")
            
            if query_value:
                if isinstance(query_value, list):
                    should_queries = []
                    for item in query_value:
                        should_queries.append({query_type: {"classification_titles": item}})
                    
                    query_filters.append({
                        "bool": {
                            "should": should_queries,
                            "minimum_should_match": 1
                        }
                    })
                else:
                    query_filters.append({query_type: {"classification_titles": query_value}})
        
        if query_filters:
            params['query'] = {"bool": {"must": query_filters}}
        
        return params

    def fetch_available_artworks(self) -> List[int]:
        all_ids: List[int] = []
        page = 1
        pages_fetched = 0

        try:
            while True:
                params = self.build_search_params(page=page)
                resp = requests.post(SEARCH_ENDPOINT, json=params, headers=HEADERS, timeout=30)

                if resp.status_code == 502:
                    print("\n❌ ARTIC API is currently unavailable (502).")
                    break

                resp.raise_for_status()
                payload = resp.json()

                hits = payload.get('data', [])
                ids_this_page = [int(item['id']) for item in hits if 'id' in item]
                all_ids.extend(ids_this_page)
                pages_fetched += 1

                if len(all_ids) >= MAX_SEARCH_RESULTS_CAP:
                    break

                pagination = payload.get('pagination', {})
                if pagination:
                    current_page = int(pagination.get('current_page', page))
                    total_pages = int(pagination.get('total_pages', current_page))
                    if current_page >= total_pages:
                        break
                else:
                    if len(ids_this_page) < SEARCH_PAGE_LIMIT:
                        break

                if pages_fetched >= MAX_SEARCH_PAGES:
                    break

                page += 1
                time.sleep(RATE_LIMIT_DELAY)

            return list(dict.fromkeys(all_ids))

        except requests.exceptions.RequestException as e:
            print(f"\n❌ Network error: {e}")
            return []
        except Exception:
            return []

    def compare_and_report(self, api_ids: List[int], existing_ids: Set[str]) -> List[int]:
        api_ids_str = {str(i) for i in api_ids}
        already_have = api_ids_str & existing_ids
        blacklisted = api_ids_str & self.blacklist_ids
        new_ids_str = api_ids_str - existing_ids - self.blacklist_ids
        new_ids = sorted([int(i) for i in new_ids_str])

        print("\n" + "="*70)
        print("COMPARISON RESULTS (ARTIC)")
        print("="*70)
        print(f"Total artworks from API:     {len(api_ids)}")
        print(f"IDs in collection:           {len(existing_ids)}")
        print(f"Blacklisted IDs:             {len(self.blacklist_ids)}")
        print(f"Overlap (API ∩ Collection):  {len(already_have)}")
        print(f"Blacklisted (API ∩ Skip):    {len(blacklisted)}")
        print(f"New artworks available:      {len(new_ids)}")
        print(f"Will download (max):         {min(MAX_NEW_ARTWORKS, len(new_ids))}")

        if new_ids:
            new_ids_list = new_ids[:50]
            print(f"\nNew artwork IDs (first {min(50, len(new_ids))}):")
            print(new_ids_list)
            if len(new_ids) > 50:
                print(f"... and {len(new_ids) - 50} more")

        print("="*70 + "\n")

        return new_ids

    # ---------- Metadata + image fetch ----------
    def fetch_artwork_metadata(self, object_id: int) -> Dict:
        """Fetch strictly required artwork metadata + config for IIIF domain."""
        try:
            # Removed heavy text fields not utilized in format_metadata. 
            # Added "config" to retrieve the correct dynamic iiif_url.
            fields = [
                "id", "title", "image_id", "is_public_domain", "artist_display", 
                "artist_title", "date_display", "medium_display", "dimensions", 
                "credit_line", "department_title", "place_of_origin", 
                "artwork_type_title", "alt_titles", "config"
            ]
            url = f"{ARTWORK_ENDPOINT}/{object_id}"
            
            # Appended HEADERS here
            resp = requests.get(url, params={"fields": ",".join(fields)}, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            payload = resp.json()

            data = payload.get('data', {})
            data['_config'] = payload.get('config', {})

            if not data.get('is_public_domain'):
                self.add_to_blacklist(object_id, "Not public domain")
                return {}

            if not data.get('image_id'):
                self.add_to_blacklist(object_id, "No image_id (search filter mismatch)")
                return {}

            return data

        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else "HTTPError"
            if status in [404, 502, 403]:
                self.add_to_blacklist(object_id, f"HTTP {status}")
            return {}
        except Exception:
            return {}

    def construct_image_url(self, image_id: Optional[str], iiif_base_url: str) -> Optional[str]:
        """Construct IIIF URL dynamically using the base URL provided by the API"""
        if not image_id or not iiif_base_url:
            return None
        return f"{iiif_base_url}/{image_id}/full/843,/0/default.jpg"

    def download_image(self, image_url: str, object_id: int) -> Optional[str]:
        if not image_url:
            return None
        try:
            # Appended HEADERS here
            resp = requests.get(image_url, headers=HEADERS, timeout=40, stream=True)
            resp.raise_for_status()
            ext = '.jpg'
            filename = f"{object_id}{ext}"
            filepath = IMAGES_OUTPUT_DIR / filename
            with open(filepath, 'wb') as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if not chunk:
                        continue
                    f.write(chunk)
            
            try:
                with Image.open(filepath) as img:
                    w, h = img.size
                    aspect_ratio = w / h
                    if aspect_ratio < 0.53 or aspect_ratio > 2.5:
                        filepath.unlink(missing_ok=True)
                        self.add_to_blacklist(object_id, f"Extreme aspect ratio: {aspect_ratio:.2f}")
                        print(f"  ⚠ Skipping {object_id}: extreme aspect ratio ({aspect_ratio:.2f})")
                        return None
            except Exception as e:
                filepath.unlink(missing_ok=True)
                print(f"  ⚠ Corrupt or unreadable image for {object_id}: {e}")
                return None

            generate_thumbnail(filepath, Path(filename).stem)
            return filename
        except requests.exceptions.RequestException:
            return None

    def clean_artist_name(self, artist_display: str) -> str:
        if not artist_display:
            return ''
        name = artist_display.split('\n')[0]
        if '(' in name:
            name = name.split('(')[0]
        return name.strip()

    def format_metadata(self, artwork_data: Dict, local_image_filename: str, iiif_base_url: str) -> Dict:
        raw_artist = artwork_data.get('artist_display', artwork_data.get('artist_title', ''))
        
        return {
            'objectID': artwork_data.get('id'),
            'title': artwork_data.get('title', 'Untitled'),
            'artistDisplayName': self.clean_artist_name(raw_artist),
            'objectDate': artwork_data.get('date_display', ''),
            'medium': (lambda m: m[0].upper() + m[1:] if m else '')(artwork_data.get('medium_display', '')),

            'dimensions': artwork_data.get('dimensions', ''),
            'department': artwork_data.get('department_title', ''),
            'culture': artwork_data.get('place_of_origin', ''),
            'creditLine': 'Art Institute of Chicago. ' + (artwork_data.get('credit_line') or ''),
            'objectURL':  f"https://www.artic.edu/artworks/{artwork_data.get('id')}",
            'isPublicDomain': artwork_data.get('is_public_domain', False),
            'image_id': artwork_data.get('image_id', ''),
            'iiifImageURL': self.construct_image_url(artwork_data.get('image_id'), iiif_base_url),
            'localImage': local_image_filename,
            'tags': artwork_data.get('alt_titles') or []
        }

    def save_metadata(self, metadata: Dict, object_id: int) -> bool:
        try:
            filepath = METADATA_OUTPUT_DIR / f"{object_id}.json"
            with open(filepath, 'w', encoding='utf-8') as f:
                json.dump(metadata, f, indent=2, ensure_ascii=False)
            return True
        except Exception:
            return False

    def append_to_artworkids(self, object_id: int) -> bool:
        try:
            if TEMP_NEWIDS_FILE.exists():
                with open(TEMP_NEWIDS_FILE, 'r', encoding='utf-8') as f:
                    try:
                        ids = json.load(f)
                    except Exception:
                        ids = []
            else:
                ids = []

            ids.append(str(object_id))
            with open(TEMP_NEWIDS_FILE, 'w', encoding='utf-8') as f:
                json.dump(ids, f, indent=2)
            return True
        except Exception:
            return False

    # ---------- Process single artwork ----------
    def process_artwork(self, object_id: int) -> bool:
        artwork_data = self.fetch_artwork_metadata(object_id)
        if not artwork_data:
            self.failed_downloads.append({'objectID': object_id, 'reason': 'Failed to fetch metadata or blacklisted'})
            return False

        time.sleep(RATE_LIMIT_DELAY)

        # Extract the dynamic IIIF base url directly from the config payload (fallback to legacy domain if missing)
        iiif_base_url = artwork_data.get('_config', {}).get('iiif_url', 'https://www.artic.edu/iiif/2')

        image_url = self.construct_image_url(artwork_data.get('image_id'), iiif_base_url)
        local_image_filename = self.download_image(image_url, object_id)
        if not local_image_filename:
            self.failed_downloads.append({'objectID': object_id, 'reason': 'Failed to download image'})
            return False

        metadata = self.format_metadata(artwork_data, local_image_filename, iiif_base_url)
        
        # Cleanup the temporary _config key before saving the payload
        if '_config' in artwork_data:
            del artwork_data['_config']

        if not self.save_metadata(metadata, object_id):
            self.failed_downloads.append({'objectID': object_id, 'reason': 'Failed to save metadata'})
            return False

        if not self.append_to_artworkids(object_id):
            self.failed_downloads.append({'objectID': object_id, 'reason': 'Failed to update artworkids.json'})
            return False

        self.successful_downloads.append({
            'objectID': object_id,
            'title': metadata['title'],
            'artist': metadata['artistDisplayName']
        })
        self.downloaded_count += 1
        return True

    # ---------- Run ----------
    def run(self):
        start_time = datetime.now()

        print("\n" + "="*70)
        print("ART INSTITUTE OF CHICAGO ARTWORK DOWNLOADER")
        print("="*70)
        print(f"Started at: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"Max new artworks to download: {MAX_NEW_ARTWORKS}")
        
        active_filters = []
        if SEARCH_PARAMS.get('isPublicDomain') is not None:
            active_filters.append(f"Public Domain: {SEARCH_PARAMS['isPublicDomain']}")
        if SEARCH_PARAMS.get('hasImages'):
            active_filters.append("Has Images: True")
        if SEARCH_PARAMS.get('isOnView') is not None:
            active_filters.append(f"On View: {SEARCH_PARAMS['isOnView']}")
        
        # Fixed bug here: referenced the dict safely
        classification = SEARCH_PARAMS.get('classification_filter', {}).get('value')
        if classification:
            active_filters.append(f"Classification: {classification}")
        
        if active_filters:
            print(f"Active filters (Elasticsearch): {', '.join(active_filters)}")
        
        print("="*70 + "\n")

        self.existing_ids = self.load_existing_ids()
        self.blacklist_ids = self.load_blacklist()

        api_ids = self.fetch_available_artworks()
        if not api_ids:
            print("❌ No artworks returned by ARTIC search. Exiting.")
            return

        new_ids = self.compare_and_report(api_ids, self.existing_ids)
        if not new_ids:
            print("✓ No new artworks to download. Collection is up to date!")
            return

        to_download = new_ids[:MAX_NEW_ARTWORKS]
        print(f"\nStarting download of {len(to_download)} artworks...\n")

        for idx, object_id in enumerate(to_download, 1):
            print(f"[{idx}/{len(to_download)}] Processing artwork {object_id}...")
            self.process_artwork(object_id)
            time.sleep(RATE_LIMIT_DELAY)

        self.print_summary(start_time)

    def print_summary(self, start_time: datetime):
        end_time = datetime.now()
        duration = end_time - start_time

        print("\n" + "="*70)
        print("DOWNLOAD SUMMARY")
        print("="*70)
        print(f"Start time:           {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"End time:             {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"Duration:             {duration.total_seconds():.1f} seconds")
        print(f"\nSuccessful downloads: {self.downloaded_count}")
        print(f"Failed downloads:     {len(self.failed_downloads)}")
        print(f"Added to blacklist:   {len(self.newly_blacklisted)}")

        if self.successful_downloads:
            print("\n✓ Successfully downloaded:")
            for item in self.successful_downloads:
                artist = item['artist'] if item['artist'] else 'Unknown Artist'
                print(f"  - {item['objectID']}: {item['title']} by {artist}")

        if self.failed_downloads:
            print("\n❌ Failed downloads:")
            for item in self.failed_downloads:
                print(f"  - {item['objectID']}: {item['reason']}")

        if self.newly_blacklisted:
            print(f"\n🚫 Added to blacklist ({DONTFETCH_FILE.name}):")
            for item in self.newly_blacklisted:
                print(f"  - {item['objectID']}: {item['reason']}")

        print("\nFiles saved to:")
        print(f"  - Metadata: {METADATA_OUTPUT_DIR}/")
        print(f"  - Images:   {IMAGES_OUTPUT_DIR}/")
        print(f"  - New IDs:  {TEMP_NEWIDS_FILE}")
        print(f"  - Blacklist: {DONTFETCH_FILE}")

        print("\n" + "="*70)
        if self.downloaded_count > 0:
            print(f"✓ Process completed successfully! Downloaded {self.downloaded_count} new artwork(s).")
        else:
            print("⚠ Process completed with no successful downloads.")
        print("="*70 + "\n")



def main():
    downloader = ChicDownloader()
    downloader.run()

if __name__ == "__main__":
    main()
