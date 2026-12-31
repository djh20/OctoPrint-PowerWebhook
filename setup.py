import os

from setuptools import setup

here = os.path.abspath(os.path.dirname(__file__))


def read_file(name):
    with open(os.path.join(here, name), encoding="utf-8") as handle:
        return handle.read()


setup(
    name="OctoPrint-PowerWebhook",
    version="0.1.3",
    description=(
        "Controls the printer power supply through a webhook, connects after power on, "
        "powers off when idle or on printer errors, and prepares the printer before "
        "print-after-upload requests."
    ),
    long_description=read_file("README.md"),
    long_description_content_type="text/markdown",
    author="djh20",
    url="https://github.com/djh20/OctoPrint-PowerWebhook",
    project_urls={
        "Source": "https://github.com/djh20/OctoPrint-PowerWebhook",
        "Issues": "https://github.com/djh20/OctoPrint-PowerWebhook/issues",
    },
    license="MIT",
    packages=["octoprint_powerwebhook"],
    include_package_data=True,
    package_data={
        "octoprint_powerwebhook": [
            "templates/*.jinja2",
            "static/js/*.js",
            "static/css/*.css",
        ]
    },
    install_requires=[
        "OctoPrint>=1.6.0",
        "requests",
    ],
    python_requires=">=3.7",
    entry_points={
        "octoprint.plugin": [
            "powerwebhook = octoprint_powerwebhook",
        ]
    },
    zip_safe=False,
)
