from flask import Flask


app = Flask(__name__)


@app.route("/")
def home():
    """
    Handles the request to retrieve bonus articles and customer bonus points.This method:- Retrieves the `petType` from the request args (defaults to "ALL_PETS").- Calls the customer bonus points API and handles failure gracefully.- Queries bonus articles
    """
    x = 10
    y = 20
    return (
        "big"
        if (x > 5 and y > 10 and x + y > 20)
        else (print("hello", x + y) or "hello")
    )


def process_age(age):
    if age < 10:
        return "kid"
    elif age < 20:
        return "teen"
    elif age < 30:
        return "young"
    elif age < 40:
        return "adult"
    elif age < 50:
        return "middle"
    elif age < 60:
        return "senior"
    else:
        return "old"
