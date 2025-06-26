from datetime import datetime
import pandas as pd


class Account:
    name = ''
    deposit = 0.0
    type1 = ''
    account_num=0
    def __init__(self,account_num2 ,name1, type2, deposit1):
        self.name = name1
        self.account_num=account_num2
        self.deposit = deposit1
        self.type1 = type2


    def make_deposit(self,amount):
        with open("data.txt", "r") as x1:
                line=x1.readlines()
                for i in range(len(line)):
                    check=line[i].split(",")
                    if check[0]==str(self.account_num):
                        fields = line[i].split(",")
                        fields[-1] = str(float(fields[-1]) + float(amount))+'\n'
                        line[i] = ",".join(fields)
                        self.deposit += float(amount)
                        break
                with open("data.txt", "w") as u:
                        u.writelines(line)
                with open("archive.txt","a") as x2:
                       x2.write(str(self.account_num)+","+self.name+","+str(datetime.now())+","+str(amount)+","+"Empty,"*2+"Empty"+"\n")   #deposit

    def delete_acc(self):
      with open("data.txt", "r") as x3:
                line=x3.readlines()
                for i in range(len(line)):
                    field=line[i].split(",")
                    if field[0]==str(self.account_num):
                        del(line[i])
                        break
                with open("data.txt", "w") as x4:
                    x4.writelines(line)
 
    def withdraw_Amount(self,amount):
        if amount>self.deposit:
            print("Not Enough Money :)")
        else:
            with open("data.txt", "r") as x5:
                line=x5.readlines()
            for i in range(len(line)):
                 check=line[i].split(",")
                 if check[0]==str(self.account_num):
                    fields = line[i].split(",")
                    fields[-1] = str(float(fields[-1]) - float(amount))+'\n'
                    line[i] = ",".join(fields)
                    self.deposit -= amount
                    print("Successful Transaction ")
                    break

            with open("data.txt", "w") as u:
                        u.writelines(line)
            with open("archive.txt","a") as x6:
                x6.write(str(self.account_num)+","+self.name+","+str(datetime.now())+","+"Empty"+","+str(amount)+","+"Empty,"+"Empty"+"\n" )  #withdraw fun
       

    def bank_statment(self):
        x12=pd.read_csv("archive.txt",index_col=False)
        print(x12[x12["Account_Number"]==self.account_num][::-1][0:3])

        


 

def account_number(n):
    with open("data.txt", "r") as x7:
                line=x7.readlines()
                for i in range(len(line)):
                    field=line[i].split(",")
                    if field[0]==str(n):
                        fields = line[i].split(",")
                        return fields


    print("sorry this account number is not found")
    return False

def return_accnum():
        with open("data.txt", "r") as x8:
                line=x8.readlines()
                field=line[-1].split(",")
                return int(field[0])

def check_accnum(n):
        with open("data.txt", "r") as x11:
                line=x11.readlines()
                for i in range(len(line)):
                    field=line[i].split(",")
                    if field[0]==str(n):
                        return True

        return False     
    
def return_name(n):
        with open("data.txt", "r") as x10:
                line=x10.readlines()
                for i in range(len(line)):
                    field=line[i].split(",")
                    if field[0]==str(n):
                        return field[1].upper()
               
def new_account():
        name=input("Enter Your Name Please : ")
        type1=input("Enter Account Type Please [ C for current || S for saving ] : ").upper()
        account_num = return_accnum() +1
        deposit = input("Enter Initial amount Please : ")
        with open("data.txt", "a") as x9:
            x9.write(str(account_num ) + "," + name + "," + type1 + "," + str(deposit) + "\n")
        print("Account Created Successfully, Your Account Number is " + str(account_num)+" Don't Forget it")

def isfloat(num):
    try:
        float(num)
        return True
    except ValueError:
        return False

def isint(num):
    try:
        int(num)
        return True
    except ValueError:
        return False

def currency_transfer(fromm , to , amount ) :
    currency = ['USD','EUR','GBP','EGP','SAR']
    while fromm not in currency or to not in currency:
      fromm = input("Exchange from (USD,EUR,GBP,EGP,SAR)  " ).upper()
      to=input("Exchange to   (USD,EUR,GBP,EGP,SAR)  " ).upper()
      if fromm not in currency or to not in currency:
          print("please enter a valid currency")
    while not isfloat(amount):
        amount = input("How Much ? ")
        if not isfloat(amount):
            print("please enter a correct value")
        else:
            amount = float(amount)
            break
    
    decc={
    "EGP":1,
    "USD":30.902,
    "SAR":8.239,
    "EUR":33.666,
    "GBP":38.6566
    }
    print("%.2f" % (decc[fromm]*float(amount)/decc[to]))


def intro2():
                print("\n\t LOG IN MAIN MENU")
                print("\t HELLO MR.",return_name(acc_num))
                print("\t1. Balance Inquiry")
                print("\t2. Withdraw")
                print("\t3. Deposit")
                print("\t4. Transfer money to another account")
                print("\t5. Delete Account")
                print("\t6. Operations Inquiry")
                print("\t7. Return to  main menu")
                print("\t8. Exit")
    

def intro():
    print("\t\t\t\t$$$$$$$$$$$$$$$$$$$$$$")
    print("\t\t\t\tBANK MANAGEMENT SYSTEM")
    print("\t\t\t\t$$$$$$$$$$$$$$$$$$$$$$")
# the start of the program
intro()
acc_num = 'a'
dec = ''
ch = ''
withdraw_money = 'a'
deposit_money = 'a'
second_accunm = 'a'
transferd_money ='a'
while True:
    print("\n\tMAIN MENU")
    print("\t1. Sign up")
    print("\t2. Log in")
    print("\t3. Currency Transfer")
    print("\t4. EXIT")
    dec = input("\nEnter a choice : ")
    if dec =='1':
        new_account()
    elif dec == '2':
           while True:
             acc_num = input("please enter the account number : ")
             if not isint(acc_num):
              print("invalid input")
             else: break

           if check_accnum(acc_num):
            l=account_number(acc_num)
            user = Account(int(l[0]),l[1],l[2],float(l[3]))
            while  True:
                intro2()
                ch = input("\nEnter a choice : ")
                if ch=='1':
                    print("Your Balance Account is : " + str(user.deposit) + " ")
                elif ch =='2':
                    while True:
                        withdraw_money = input("please enter the money you want to withdraw : ")
                        if not isfloat(withdraw_money):
                            print("invalid input")
                        else:
                            break
                    user.withdraw_Amount(float(withdraw_money))
                elif ch =='3':
                    while True:
                        deposit_money = input("please enter the money you want to deposit : ")
                        if not isfloat(deposit_money):
                            print("invalid input")
                        else:
                            break
                    user.make_deposit(float(deposit_money))
                    print("Successful Transaction ")
                elif ch =='4':
                    while True:
                        second_accunm = input("please enter the account number you want to transfer to : ")
                        if not isint(second_accunm):
                            print("invalid input")
                        else:
                            break
                    if check_accnum(second_accunm):
                        l2 = account_number(second_accunm)
                        user2 = Account(l2[0], l2[1], l2[2], float(l2[3]))
                        while True:
                            transferd_money = input("please enter the money you want to transfer : ")
                            if not isfloat(transferd_money):
                                print("invalid input")
                            elif float(transferd_money) > float(user.deposit):
                                print("not enough money to transfer :)")
                            else:
                                user.withdraw_Amount(float(transferd_money))
                                user2.make_deposit(float(transferd_money))
                                with open("archive.txt", "a") as x:
                                    x.write(str(user.account_num) + "," + str(user.name) + "," + str(
                                        datetime.now()) + "," + "Empty" + "," + "Empty" + "," + str(
                                        transferd_money) + "," + str(user2.account_num) + "\n")  # transfer
                                break
                    else:
                        print("NOT FOUND , returning to the log in main menu")
                elif ch =='5':
                    user.delete_acc()
                    print("Your Balance Account is : " + str(user.deposit) + " ")
                    print("The Account has been DELETED ")
                    break
                elif ch =='6':
                    user.bank_statment()
                elif ch =='7': break
                elif ch =='8': exit()
                print("*" * 60)
                print("*" * 60)
           else : print("NOT FOUND , returning to the main menu")


    elif dec == '3':
        currency_transfer('A','B','a')
    elif dec == '4':
        print("Thanks For Using Our Program")
        break
    else:
        print("Please Enter a Valid Choice : ")
 
