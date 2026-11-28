build:
    podman build -t ewa-bot:latest .
dev:
    just build
    podman run --rm -it --env-file=.env -v ./data:/app/data:z ewa-bot:latest
format:
    uvx ruff format .