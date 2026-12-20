# CortexForge Docker Configuration

## Quick Start

```bash
# Build
docker build -t cortexforge:1.0.0 .

# Run
docker run -d -p 8731:8731 --name cortexforge cortexforge:1.0.0

# Check health
curl http://localhost:8731/api/health
```

## Production Deployment

```bash
# With persistent data volume
docker run -d -p 8731:8731 \
  --name cortexforge \
  -v cortexforge-data:/app/data \
  cortexforge:1.0.0

# With environment variables
docker run -d -p 8731:8731 \
  --name cortexforge \
  -e PYTHONUNBUFFERED=1 \
  cortexforge:1.0.0
```

## Docker Compose

Create `docker-compose.yml`:

```yaml
version: '3.8'
services:
  cortexforge:
    build: .
    ports:
      - "8731:8731"
    volumes:
      - cortexforge-data:/app/data
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8731/api/health')"]
      interval: 30s
      timeout: 3s
      retries: 3

volumes:
  cortexforge-data:
```

Then run:
```bash
docker-compose up -d
```

## Security Notes

- Container runs as non-root user `cortexforge`
- No cloud connections (localhost-only binding by default)
- Per-account API token authentication
- 8 MiB body size limit
- Host header validation in place

## Port Mapping

| Container | Host | Description |
|-----------|------|-------------|
| 8731 | 8731 | CortexForge API (localhost only) |

## Data Persistence

Database file: `/app/data/cortexforge.db`

Mount a volume to preserve data:
```bash
docker run -v /host/path/to/data:/app/data cortexforge:1.0.0
```

## API Token Management

```bash
# Create account inside container
docker exec -it cortexforge python3 -c "
import urllib.request, json
req = urllib.request.Request('http://127.0.0.1:8731/api/account/create',
    data=json.dumps({'email':'admin@example.com','password':'Str0ngPass!','display_name':'Admin'}).encode(),
    headers={'Content-Type': 'application/json'})
print(urllib.request.urlopen(req).read().decode())
"
```

## Testing

```bash
# Run tests inside container
docker exec cortexforge python3 -m pytest -q

# Run platform tests
docker exec cortexforge python3 scripts/test_platforms.py
```