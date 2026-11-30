"""Run during the Render build: downloads the free-plan voices so the first clip is fast and a restart forgets nothing.

It never fails the build: any problem is printed and the script still exits 0 (voices are then fetched on first use instead).
"""
import sys


def main(http_get=None, count=None):
    try:
        import requests
        import vyra_piper
        import vyra_voice
        http_get = http_get or requests.get
        count = count or vyra_voice.FREE_VOICES
        catalog = vyra_piper.curate(http_get(vyra_piper.VOICES_JSON_URL, timeout=60).json())
        names = []
        for v in catalog[:count]:
            parsed = vyra_piper.parse_id(v["id"])
            if parsed and parsed[0] not in names: names.append(parsed[0])
        done = 0
        for name in names:
            try: vyra_piper.ensure_files(name, http_get); done += 1
            except Exception as e: print(f"skipped {name}: {type(e).__name__}")
        print(f"Voices ready: {done} of {len(names)}")
    except Exception as e:
        print(f"Voice prefetch skipped: {type(e).__name__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
