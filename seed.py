"""The synthetic preview is isolated from database-backed places."""

if __name__ == "__main__":
    print("Тестовые места доступны в локальном стенде: "
          "python -m uvicorn tests.preview_app:app --port 8013. База данных не используется.")
