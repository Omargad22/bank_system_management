# Bank Management System

A simple command-line Bank Management System written in Python. This project allows users to create accounts, deposit and withdraw money, transfer funds, view statements, and perform currency conversions. All data is stored in plain text files.

## Features

- **Account Creation**: Sign up for a new bank account.
- **Deposit/Withdraw**: Add or remove funds from your account.
- **Balance Inquiry**: Check your current balance.
- **Money Transfer**: Transfer funds between accounts.
- **Account Deletion**: Remove your account from the system.
- **Transaction History**: View your last three operations.
- **Currency Conversion**: Convert between USD, EUR, GBP, EGP, and SAR.
- **Data Persistence**: All data is stored in `data.txt` and `archive.txt`.

## Requirements

- Python 3.x
- pandas

Install dependencies with:
```bash
pip install pandas
```

## How to Run

1. Make sure `final.py`, `data.txt`, and `archive.txt` are in the same directory.
2. Run the program:
   ```bash
   python final.py
   ```
3. Follow the on-screen menu instructions.

## File Structure

- `final.py` — Main program file containing all logic and menu.
- `data.txt` — Stores account information in CSV format:
  ```
  account_number,name,account_type,deposit
  1200,MOHAMED,S,52500
  ...
  ```
- `archive.txt` — Stores transaction history in CSV format:
  ```
  Account_Number,Name,Date&Time,Deposit,Withdraw,Transfer,Sent_acc
  1000,omar,2023-05-13 22:05:17.199457,Empty,100.0,Empty,Empty
  ...
  ```
- `final.pyproj` — (Optional) Project file for some IDEs.

## Usage

- **Sign Up**: Create a new account and remember your account number.
- **Log In**: Enter your account number to access your account.
- **Deposit/Withdraw**: Enter the amount to deposit or withdraw.
- **Transfer**: Enter the recipient's account number and the amount.
- **Currency Transfer**: Convert between supported currencies.
- **Delete Account**: Permanently remove your account.
- **View Statement**: See your last three transactions.

## Notes

- All data is stored in plain text files. Deleting these files will erase all accounts and history.
- The program is designed for educational/demo purposes and is not secure for real banking use.
- Make sure to enter valid inputs as prompted to avoid errors. 