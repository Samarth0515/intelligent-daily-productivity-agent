from datetime import date
from models.task import Task

task = Task(
    name="Learn LangChain",
    duration_minutes=120,
    task_date=date.today()
)

print(task)

print(task.model_dump(mode="json"))
