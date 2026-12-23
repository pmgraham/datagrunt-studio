IMAGE    := datagrunt-studio
NAME     := datagrunt-studio
DATA_DIR         := $(CURDIR)/.container-data
CONTAINER_MEMORY ?= 4G

-include .env

RUNTIME := $(shell if command -v container >/dev/null 2>&1; then echo apple; \
  elif command -v docker >/dev/null 2>&1; then echo docker; fi)

.PHONY: dev setup build templ css worker-sync upgrade-datagrunt test lint smoke container-build up down logs status check-cli

worker-sync:
	cd worker && uv sync --python 3.12 --extra dev

upgrade-datagrunt:
	cd worker && uv sync --python 3.12 --upgrade-package datagrunt --extra dev

dev:
	@test -x worker/.venv/bin/python || (cd worker && uv sync --python 3.12)
	go run ./cmd/studio

setup:
	go run ./cmd/studio setup

templ:
	templ generate

css:
	tailwindcss -i internal/ui/static/input.css -o internal/ui/static/app.css --minify

build:
	mkdir -p bin
	go build -trimpath -o bin/studio ./cmd/studio

test:
	go test -race ./...
	cd worker && uv run pytest -q

lint:
	go vet ./...
	cd worker && uv run ruff check studio_worker tests && uv run ruff format --check .

smoke: build
	./scripts/smoke.sh

check-cli:
	@test -n "$(RUNTIME)" || { \
	  echo "error: no container runtime found - install Apple Container or Docker"; exit 1; }

ifeq ($(RUNTIME),docker)

container-build: check-cli
	docker compose build

up: check-cli
	docker compose up --detach --build
	@echo "Datagrunt Studio: http://127.0.0.1:3000"

down: check-cli
	docker compose down

logs: check-cli
	docker compose logs --follow

status: check-cli
	docker compose ps

else

container-build: check-cli
	container build -t $(IMAGE) .

up: container-build
	@mkdir -p $(DATA_DIR)/secrets && chmod 0700 $(DATA_DIR) $(DATA_DIR)/secrets
	container run --detach --name $(NAME) \
	  --memory $(CONTAINER_MEMORY) \
	  --publish 127.0.0.1:3000:3000 \
	  -e STUDIO_HOST=0.0.0.0 \
	  -e STUDIO_ALLOW_NON_LOOPBACK=1 \
	  -e STUDIO_SECRETS_DIR=/data/secrets \
	  --volume $(DATA_DIR):/data \
	  $(IMAGE)
	@echo "Datagrunt Studio: http://127.0.0.1:3000"

down: check-cli
	-container stop $(NAME) && container delete $(NAME)

logs: check-cli
	container logs $(NAME)

status: check-cli
	container list --all

endif
