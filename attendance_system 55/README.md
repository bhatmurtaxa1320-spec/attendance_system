# GPS Employee Attendance System

Flask website (SQLite locally, Postgres on Vercel) for employee attendance with GPS verification.

## Features
**Admin:** monthly attendance calendar per employee, add / disable employees, reset passwords, set attendance by hand
(Present, Late, Half Day, Absent, Leave), set office GPS location and radius,
see check-in points on a map, download a monthly CSV.

**Employee:** GPS check-in and check-out (only inside the office radius),
automatic "Late" marking, view own history.

## Run on your computer
1. Install Python 3.9+ from python.org (on Windows tick "Add Python to PATH").
2. Windows: double-click `run_windows.bat`.
   Mac / Linux:

       pip install -r requirements.txt
       python3 app.py

3. Open http://127.0.0.1:5000

## First-time setup
1. On the first screen, enter your **company name** and create the admin account.
   The company name is permanent, so check the spelling.
2. **Office GPS** page: set the office location, radius and late time.
3. **Employees** page: add employees and give each a username and password.
4. Employees log in and press **Check In**.

A laptop has no GPS chip and its location can be far off. If saving or checking
in fails on accuracy, type the office coordinates from Google Maps and test
check-in on a phone.

## Put it online (Vercel)
Phone browsers allow GPS only over HTTPS, so employees need the online version.
Follow `VERCEL_GUIDE.txt`.

## Settings
- Time zone defaults to India (UTC+5:30). Change with the environment variable
  `TZ_OFFSET_MINUTES`.
- On your computer data is in `attendance.db`. On Vercel it is in the Postgres database.

## Limitations
- Location is read at check-in and check-out only; there is no continuous tracking.
- GPS can be faked with mock-location apps, so treat it as a check, not proof.
- No limit on repeated login attempts; use strong passwords.
- Shifts that cross midnight are not supported.
