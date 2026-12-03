
from agent import ProductivityAgent
from database.connection import initialize_database


def main():

    initialize_database()

    agent = ProductivityAgent()

    print("=" * 45)
    print("Intelligent Daily Productivity Agent")
    print("Type 'exit' to quit.")
    print("=" * 45)

    while True:

        user_input = input("\nYou: ").strip()

        if user_input.lower() in {"exit", "quit"}:
            print("Agent: Goodbye!")
            break

        if not user_input:
            continue

        response = agent.run(user_input)

        print(f"\nAgent: {response}")


if __name__ == "__main__":
    main()
