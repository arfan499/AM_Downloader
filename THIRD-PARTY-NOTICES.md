# Third-party notices

AM Downloader itself is MIT licensed (see `LICENSE`). The Windows builds embed the following
components; their licences are reproduced or referenced below.

## Python 3.12

Copyright (c) 2001-2024 Python Software Foundation. All rights reserved.

Licensed under the Python Software Foundation License Version 2 (PSF-2.0), a permissive,
OSI-approved licence that allows redistribution of binaries. The full text ships with the
Python distribution and is available at https://docs.python.org/3/license.html

## Tcl/Tk 8.6

Tcl/Tk is distributed under a BSD-style licence. The full text is included in the Windows
build as `_internal/_tk_data/license.terms`.

## PyInstaller

The packaging tool is GPLv2-or-later **with a special exception** which allows it to be used
to build and distribute non-free programs, including commercial ones. That exception is what
makes shipping an MIT-licensed application as a PyInstaller bundle permissible. See
https://pyinstaller.org/en/stable/license.html

The PyInstaller bootloader code embedded in the executable remains under its own licence; the
exception covers its use in the bundle.

## No other third-party code

The application imports only the Python standard library and tkinter at runtime. There are no
pip dependencies in the shipped application.

## What this does not cover

This file describes the software licence only. It says nothing about the copyright status of
files you choose to download with the application; that is your responsibility and depends on
the source. The application has no built-in sources, no index of content, and no torrent
support.
