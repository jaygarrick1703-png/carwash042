"""Тест пакетного импорта: 30 PDF, сгенерированных НАСТОЯЩИМ pdf_generator.py, в одном ZIP
вместе с мусором (скрытые файлы, __MACOSX, txt, битый PDF, дубль дня). Проверяет, что после
импорта calculate_summary() даёт ТЕ ЖЕ суммы и зарплаты, что и для оригинала.
Запуск из корня проекта:  python test_pdf_zip_import.py"""
import os, sys, io, json, zipfile, random, tempfile
os.environ["DATA_DIR"]=tempfile.mkdtemp()
sys.path.insert(0,'.')
import config, sessions
from calculator import calculate_summary
from pdf_generator import generate_pdf
import pdf_zip_importer as z

random.seed(7)
EMPS=["Артём","Денис","Максим"]; SVC=[("Комплексная мойка",2000),("3х фазная мойка",1800),("Детейлинг мойка",7000),("Консервант кузова",500)]
def make_day(date, n, admin="Ирина"):
    cars=[]
    for i in range(n):
        s=random.choice(SVC); pay=random.choice(["нал","безнал","visa"])
        cars.append({"num":i+1,"car":f"Авто {i+1}","employee":random.choice(EMPS),"service":s[0],"price":s[1],"payment":pay,
                     "service_keys":["complex"],"price_breakdown":{"k":{"name":s[0],"price":s[1],"percent":0.3}}})
    return {"date":date,"branch":"Карла Маркса","cars":cars,"products":[{"name":"Ароматизатор","price":300,"payment":"нал"}],
            "expenses":[{"name":"Химия","amount":450}],"incomes":[],"loyalty":[],"admin_percent":0.1,"admin_name":admin,"fixed_rates":{},"admin_fixed_rate":0}
tmp=tempfile.mkdtemp()
originals={}
buf=io.BytesIO()
with zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as zf:
    for k in range(30):  # 30 разных дней
        date=f"{k+1:02d}.11.2026"; day=make_day(date, random.randint(5,26))
        summ=calculate_summary(day); p=os.path.join(tmp,f"{k}.pdf"); generate_pdf(day,summ,p)
        originals[date]=summ
        # имена как из проводника Windows: часть без UTF-8 флага (cp866)
        zf.write(p, f"Касса_Карла_Маркса_{date}.pdf")
    zf.writestr("__MACOSX/._x.pdf", b"junk"); zf.writestr("readme.txt", b"hi"); zf.writestr(".hidden.pdf", b"x")
    zf.writestr("битый.pdf", b"%PDF-1.4 not really"); 
    zf.writestr("чужой.pdf", open(os.path.join(tmp,"0.pdf"),"rb").read()[:200])
    zf.writestr("подпапка/дубль_05.pdf", open(os.path.join(tmp,"4.pdf"),"rb").read())  # второй PDF на 05.11
data=buf.getvalue(); print("zip bytes",len(data))

import time; t=time.time()
res=z.parse_zip(data, progress=lambda i,n: None)
print("parsed",len(res["items"]),"errors",len(res["errors"]),"notes",res["notes"],"%.1fs"%(time.time()-t))
for n,m in res["errors"]: print("  ERR",n,"->",m[:70])
for it in res["items"]: it["day"]["branch"]="Карла Маркса"
final,warns=z.dedupe(res["items"]); print("after dedupe",len(final),"warns",warns)
sessions.overwrite_archive_days([(i["day"]["branch"],i["day"]["date"],{k:v for k,v in i["day"].items() if not k.startswith("_")}) for i in final])
arch=sessions.load_archive()["Карла Маркса"]; print("archive days",len(arch))
bad=0
for date,orig in originals.items():
    s2=calculate_summary(arch[date])
    for key in ("grand_total","cash","visa","beznal"):
        if orig.get(key)!=s2.get(key): bad+=1; print("MISMATCH",date,key,orig.get(key),s2.get(key))
    if orig.get("washer_salaries")!=s2.get("washer_salaries"): bad+=1; print("SAL MISMATCH",date,orig.get("washer_salaries"),s2.get("washer_salaries"))
print("mismatches:",bad)

# граничные случаи
for name,blob in [("не zip",b"hello"),("пустой zip",(lambda b:(zipfile.ZipFile(b,"w").close(),b.getvalue())[1])(io.BytesIO()))]:
    try: z.parse_zip(blob); print(name,"-> NO ERROR?!")
    except z.ZipImportError as e: print(name,"->",e)
b2=io.BytesIO()
with zipfile.ZipFile(b2,"w") as zf:
    for i in range(z.MAX_FILES+1): zf.writestr(f"{i}.pdf",b"x")
try: z.parse_zip(b2.getvalue())
except z.ZipImportError as e: print(">лимита ->",e)
