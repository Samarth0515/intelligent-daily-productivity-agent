
from datetime import date

from database.connection import initialize_database
from repositories.task_repository import TaskRepository
from models.task import Task


initialize_database()

repository = TaskRepository()

task = Task(
    name="Learn LangChain",
    duration_minutes=120,
    task_date=date.today()
)

created_task = repository.create(task)

print("Created task:", created_task.id)

print("Today's tasks:")

for task in repository.get_by_date(date.today()):
    print(task.name, task.duration_minutes)
