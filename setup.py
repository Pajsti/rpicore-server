from setuptools import setup, find_packages

setup(
    name="rpicore",
    version="0.1.0",
    description="All-in-one Raspberry Pi home server CLI",
    author="you",
    python_requires=">=3.10",
    packages=find_packages(),
    include_package_data=True,
    package_data={
        "rpicore": ["../config/**/*.yaml"],
    },
    install_requires=[
        "click>=8.1",
        "pyyaml>=6.0",
        "psutil>=5.9",
    ],
    extras_require={
        "gpio":    ["RPi.GPIO>=0.7"],
        "camera":  ["opencv-python-headless>=4.8"],
        "storage": [],
    },
    entry_points={
        "console_scripts": [
            "rpicore=rpicore.main:main",
        ],
    },
)
