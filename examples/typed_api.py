"""
Typed endpoints: an API class, a router with its handlers and a pipeline.

TodoApi builds the requests and parses the responses. The handlers receive Todo objects and pass
them to the pipeline, and on_error reports the users that could not be fetched. See
docs/concepts/endpoints.rst for the details.

Set TODO_API_URL to use another server.

Run it:

    $ recadero typed_api
"""

import os
from collections import Counter
from dataclasses import dataclass

from recadero import Call, Pipeline, Recadero, Request, Response, Router, Schedule

USERS = (1, 2, 3)


@dataclass
class Todo:
    user_id: int
    title: str
    completed: bool


async def parse_todos(response: Response) -> list[Todo]:
    return [Todo(row["userId"], row["title"], row["completed"]) for row in await response.json()]


class TodoApi:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def list_todos(self, user_id: int) -> Call[list[Todo]]:
        return Call(Request(f"{self.base_url}/users/{user_id}/todos"), parse_todos)


router = Router()


@router.on(TodoApi.list_todos)
async def on_todos(todos: list[Todo], user_id: int, source: str, pipeline: Pipeline[Todo]):
    print(f"User {user_id}: {len(todos)} todos ({source})")
    for todo in todos:
        await pipeline(todo)


@router.on_error(TodoApi.list_todos)
async def on_todos_error(exc: Exception, user_id: int):
    print(f"User {user_id} skipped: {type(exc).__name__}")


class CountTodos:
    def __init__(self):
        self.counts = Counter[bool]()

    async def put_item(self, item: Todo) -> Todo:
        self.counts[item.completed] += 1
        return item

    async def close(self):
        print(f"{self.counts[True]} of {self.counts.total()} todos completed")


async def fetch_todos(schedule: Schedule, api: TodoApi):
    for user_id in USERS:
        await schedule.using(source="nightly")(api.list_todos, user_id)


def app() -> Recadero:
    worker = Recadero(fetch_todos)
    worker.add_dependencies(api=TodoApi(os.getenv("TODO_API_URL", "https://jsonplaceholder.typicode.com")))
    worker.pipeline.add(Todo, CountTodos())
    worker.include(router)
    return worker
