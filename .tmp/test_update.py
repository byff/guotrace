import asyncio
from updates import latest_version, VERSION, SOURCE

print('VERSION (local):', VERSION)
print('SOURCE:', SOURCE)

async def main():
    try:
        v = await latest_version()
        print('latest from byff fork:', v)
    except Exception as e:
        print('FAILED:', type(e).__name__, e)

asyncio.run(main())
