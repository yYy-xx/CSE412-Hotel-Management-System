"""Entry point for the Hotel Management System."""

from flask import Flask, redirect, url_for, render_template
import psycopg2

from routes.search import search_bp
from routes.manage import manage_bp

def create_app():

    app = Flask(__name__)

    app.register_blueprint(search_bp)
    app.register_blueprint(manage_bp)

    # Register additional feature blueprints here

    @app.get("/")
    def home():
        return redirect(
            url_for("search.reservations")
        )

    @app.errorhandler(psycopg2.Error)
    def database_error(error):

        app.logger.error(
            "Database operation failed (SQLSTATE: %s)",
            error.pgcode
        )

        return render_template("error.html"), 503

    return app

app = create_app()

if __name__ == "__main__":

    app.run(
        host="127.0.0.1",
        port=5000
    )