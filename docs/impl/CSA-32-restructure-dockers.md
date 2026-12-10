# CSA-32 Get both docker containers and individual components running separately working in dev environment

## Docker container(s) problems 
  - `customer-support` service cannot access `redis` service (Network connection refused). localhost:6379 is not `(Container) Network customer-support-agents_default` can access
  - It does not start slack-webhook.
## Get customer-support service the access to redis service
  - Add REDIS_URL environment variable with the `host: redis` for container inter-service access  
  ```docker-compose.yml
  customer-support:

    environment:
      REDIS_URL: redis://:${REDIS_PASSWORD}@redis:6379
  ```
  - Keep `REDIS_URL=redis://:${REDIS_PASSWORD}@localhost:6379` in the `.env` so that individual components running separately in dev and unit test are still able to access Redis in local network
  
## Dockerfile renamed to Dockerfile.main, and add Dockerfile.slack_webhook
  - docker compose starts customer-support service built on Dockerfile.main and slack-webhook built on Dockerfile.slack_webhook.
  ```docker-compose.yml
  services:
    customer-support:
      container_name: customer-support
      build:
        context: .
        dockerfile: Dockerfile.main

    slack-webhook:
      container_name: slack-webhook
      build:
        context: .
        dockerfile: Dockerfile.slack_webhook    
  ```
  - customer-support and slack-webhook need to share LangGraph named_volume (`memory_data`) because SQLite needs file locking that works across the two processes, and a named volume (a real Linux filesystem inside Docker) provides that reliably, unlike a macOS bind mount.
  ```docker-compose.yml
  services:
    customer-support:

      volumes:
        - memory_data:/app/data

    slack-webhook:

      volumes:
        - memory_data:/app/data

      
  volumes:
    redis_data:
    memory_data:
   
  ```
  - Dockerfile.slack_webhook is purely FastAPI service and definitively there is no UI build is needed. 
  - I move helper.py, memory.py, path.py and text_safety.py to shared folder and rename `workflow` to `workflows` for naming consistency
  - Clean up Dockerfile.slack_webhook as the followings:
  ```Dockerfile.slack_webhook
  COPY backend/slack_webhook.py backend/pyproject.toml backend/uv.lock ./backend/
  COPY backend/shared ./backend/shared
  COPY backend/adapters ./backend/adapters
  COPY backend/models/slack_model.py  backend/models/customer_support_model.py ./backend/models/
  ```
  - Clean up Dockerfile.main as the followings (stripped off tests and scripts folders):
  ```
  COPY backend/main.py backend/pyproject.toml backend/uv.lock ./backend/
  COPY backend/shared ./backend/shared
  COPY backend/adapters ./backend/adapters
  COPY backend/models ./backend/models
  COPY backend/routes ./backend/routes
  COPY backend/services ./backend/services
  COPY backend/workflows ./backend/workflows

  ```
  - Add `backend/**/.claude` to .dockerignore
  - Add `shared/serde_registry.py` with minimum effort and inject the `serde`  to all savers: `AsyncSqliteSaver`, AsyncPostgresSaver, and InMemorySaver to get rid of the following errors for some models
  ``` bash
  WARNING:langgraph.checkpoint.serde.jsonplus:Deserializing unregistered type models.customer_support_model.CustomerContext from checkpoint. This will be blocked in a future version. Set LANGGRAPH_STRICT_MSGPACK=true to block now, or add to allowed_msgpack_modules to allow explicitly: [('models.customer_support_model', 'CustomerContext')]

  ```

   