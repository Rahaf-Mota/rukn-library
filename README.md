# حروف | Horoof — نظام توصية كتب مخصّص

مشروع تخرج: موقع ويب عربي (RTL) يقترح كتبًا بحسب **هدف القراءة** الذي يختاره المستخدم وتقييماته وتفضيلاته، ويشرح سبب كل اقتراح.
مبني على فكرة الورقة *Personalized Book Recommendation System using Machine Learning Algorithm* (IJACSA): تمثيل الكتب بـ TF-IDF،
تجميع K-means، وتشابه جيب التمام — مع إضافات موضّحة في [docs/ALGORITHMS.md](docs/ALGORITHMS.md).

> **تنبيه صريح عن البيانات.** النسخة الموجودة في المشروع تعمل على **عيّنة اصطناعية** (`data/sample`): ١٢٨ كتابًا حقيقيًا
> (عناوين ومؤلفون وسنوات حقيقية) لكن **التقييمات مولَّدة اصطناعيًا**. بيانات Goodreads-10k الحقيقية **لم تُحمَّل ولم تُجرَّب** في هذا المشروع بعد.
> كل الأرقام في [docs/EVALUATION.md](docs/EVALUATION.md) تخص العيّنة الاصطناعية فقط، وهي تثبت أن المسار يعمل، لا جودة التوصية في الواقع.

## ماذا ينفّذ المشروع فعلًا

| المكوّن | الحالة | أين |
|---|---|---|
| قاعدة بيانات SQLite بـ ١٨ جدولًا (مستخدمون، كتب، تقييمات، أهداف، مفضلة، سجل قراءة، …) | منفّذ ومُختبر | `horoof/migrations/001_init.sql` |
| فحص وتنظيف البيانات (تقرير، حذف المكرر/غير الصالح، عدم حذف التقييمات المنخفضة افتراضيًا) | منفّذ ومُختبر | `horoof/ml/data.py` |
| توصية مبنية على المحتوى (TF-IDF + cosine) | منفّذ ومُختبر | `horoof/ml/content.py` |
| تصفية تعاونية (baseline + SVD مقطوع + fold-in للمستخدم الجديد) | منفّذ ومُختبر | `horoof/ml/collab.py` |
| K-means لتجميع الكتب | منفّذ ومُختبر (يُستخدم في «كتب مشابهة» وكخط أساس في التقييم) | `horoof/ml/clustering.py` |
| ربط الكتب بسبعة أهداف قرائية (قواعد وسوم + كلمات مفتاحية، قابلة للتعديل من الإدارة) | منفّذ ومُختبر | `horoof/ml/goals.py` |
| توصية هجينة بأوزان قابلة للضبط وبدائل عند نقص البيانات | منفّذ ومُختبر | `horoof/ml/hybrid.py` |
| أسباب عربية لكل توصية لا تناقض الحساب | منفّذ ومُختبر | `horoof/ml/explain.py` |
| تقييم دون تسرّب (Precision/Recall/NDCG/MAP@K، RMSE/MAE، Coverage، Diversity) | منفّذ ومُشغَّل على العيّنة | `horoof/ml/evaluate.py` |
| واجهة ويب: رئيسية، اختيار الهدف، النتائج، تفاصيل كتاب، بحث، دخول/تسجيل، ملف شخصي، لوحة إدارة | منفّذ ومُختبر | `horoof/web/`, `horoof/templates/` |
| أصوات النقر (Web Audio) مع زر كتم، وألوان كحلي/ذهبي/تيل | منفّذ (الصوت جُرّب برمجيًا: عدّ الأنغام، لا سماعًا) | `horoof/static/js/app.js`, `css/app.css` |

**غير منفّذ (لا تفترضه):** الكتب الإلكترونية والمسموعة، تأكيد البريد (استعادة كلمة المرور منفّذة لكنها تتطلب إعداد بريد؛ انظر docs/DEPLOYMENT.md)، صور أغلفة حقيقية
(الأغلفة مرسومة بـ CSS من العنوان)، نشر إنتاجي (الخادم المدمج لأغراض التطوير فقط).

## المتطلبات

- Python 3.11+ (جُرّب على 3.13)
- الحزم في `requirements.txt`: Flask، Werkzeug، numpy، pandas، scipy، scikit-learn
- لا حاجة لـ pytest؛ الاختبارات بـ `unittest` من المكتبة القياسية.
- (اختياري) اتصال بالإنترنت لتحميل خطوط Google Fonts؛ بدونها يستخدم الموقع خطوط النظام.

## التثبيت والتشغيل

```bash
cd horoof
python -m venv .venv && source .venv/bin/activate      # ويندوز: .venv\Scripts\activate
pip install -r requirements.txt

python manage.py setup          # قاعدة البيانات + العيّنة الاصطناعية + الاستيراد + بناء النموذج
python manage.py createadmin --username admin --email you@example.com   # يطلب كلمة المرور
python manage.py run            # http://127.0.0.1:5000
```

`setup` يستخدم `data/raw` إن وُجدت فيه ملفات حقيقية، وإلا يولّد/يستخدم العيّنة الاصطناعية ويطبع تحذيرًا.
شريط أصفر أعلى كل صفحة يذكّر بأن البيانات تجريبية ما دام المصدر عيّنة.

### استخدام بيانات Goodbooks-10k الحقيقية (على جهازك)

```bash
python manage.py download       # ينزّل books/ratings/book_tags/tags.csv إلى data/raw  (يحتاج إنترنت)
python manage.py setup          # يستورد ويدرّب على البيانات الحقيقية
python manage.py evaluate       # تقييم حقيقي بدل التقييم الاصطناعي
```

لم يُنفَّذ هذا المسار على البيانات الحقيقية داخل بيئة التطوير (الوصول إلى GitHub محجوب منها)، فلا نعرف زمن التشغيل ولا النتائج على ١٠ آلاف كتاب و٦ ملايين تقييم.
مجموعة Goodbooks-10k الأصلية بلا وصف للكتب، لذا تعتمد التوصية بالمحتوى هناك على العنوان والمؤلف والوسوم فقط.

## أوامر `manage.py`

| الأمر | الوظيفة |
|---|---|
| `setup` | `initdb` + عيّنة (إن لم توجد بيانات) + `ingest` + `build` |
| `download` | تنزيل البيانات الحقيقية إلى `data/raw` |
| `sample [--users N --seed S]` | توليد العيّنة الاصطناعية في `data/sample` |
| `initdb` | إنشاء/ترقية المخطط وزرع الأنواع والأهداف |
| `ingest [--data-dir D --min-rating R]` | فحص وتنظيف وتحميل مجموعة بيانات إلى القاعدة |
| `build` | تدريب النماذج وحفظها في `artifacts/` |
| `evaluate [--max-users N --seed S]` | تقييم دون تسرّب → `artifacts/evaluation.json` |
| `createadmin --username U --email E` | إنشاء مشرف (كلمة المرور تُسأل أو من `HOROOF_ADMIN_PASSWORD`) |
| `seed-demo` | حساب قارئ تجريبي بكلمة مرور عشوائية تُطبع مرة واحدة |
| `run [--host H --port P]` | تشغيل الخادم |

## الإعداد (متغيرات البيئة)

انسخ `.env.example` إلى `.env`. أهمها: `HOROOF_SECRET_KEY` (إن تُرك فارغًا يُولَّد مفتاح عشوائي في `instance/secret_key`)،
`HOROOF_DB`، `HOROOF_DATA_DIR`، `HOROOF_WEIGHTS` (أوزان الدمج بصيغة JSON)، `HOROOF_MIN_RATING`، `HOROOF_HTTPS=1` عند التشغيل خلف HTTPS، و`HOROOF_TRUSTED_PROXIES` (عدد الوكلاء العكسيين الموثوقين؛ الافتراضي ٠) و`HOROOF_HSTS_SECONDS`. تفاصيل الشبكة والتشغيل: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).
لا توجد كلمات مرور أو مفاتيح مكتوبة في الشيفرة.

## تشغيل الاختبارات

```bash
python -m unittest discover -s tests -t . -v
```

النتيجة المسجَّلة عند كتابة هذه الوثيقة: `Ran 79 tests ... OK (expected failures=1)`. الفشل المتوقع الواحد موثّق في [docs/EVALUATION.md](docs/EVALUATION.md).

## بنية المجلدات

```
manage.py            واجهة سطر الأوامر
horoof/              الحزمة الرئيسية
  __init__.py        create_app: الإعداد، السجلات، قاعدة البيانات لكل طلب، الأخطاء
  config.py db.py    الإعدادات، SQLite والهجرات
  ml/                النماذج والتقييم (لا تعتمد على Flask)
  services/          الاستيراد، إدارة النموذج، المستخدمون، استعلامات الكتب
  web/               المسارات: pages، auth، api، admin + common (الأمان)
  templates/ static/ الواجهة
  sample_data.py     مولّد العيّنة الاصطناعية
scripts/             download_data.py
tests/               اختبارات unittest (٧٩)
data/sample          العيّنة الاصطناعية   |  data/raw  بيانات حقيقية (فارغ)
artifacts/           النموذج المدرَّب ونتيجة التقييم (يُولَّدان)
docs/                الوثائق
```

## الوثائق

- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — إعدادات الشبكة والوكيل وHTTPS وخطوات التشغيل الإنتاجي المحلي وما لم يُقرَّر بعد
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — المعمارية وتدفق البيانات ومخطط القاعدة والأمان
- [docs/ALGORITHMS.md](docs/ALGORITHMS.md) — الخوارزميات كما هي منفّذة بالصيغ والمعاملات
- [docs/EVALUATION.md](docs/EVALUATION.md) — الاختبارات والمقاييس والنتائج (الاصطناعية) والقيود
- [docs/DEFENSE_GUIDE.md](docs/DEFENSE_GUIDE.md) — دليل المناقشة وأسئلة محتملة وإجاباتها

## الحدود المهمة

- الأهداف («المزاج») اختيار طوعي لنوع القراءة؛ لا يستنتج النظام أي حالة نفسية ولا يقدّم نصيحة علاجية.
- ربط الكتب بالأهداف قائم على قواعد (وسوم وكلمات) وقد يخطئ؛ يمكن للمشرف تصحيحه يدويًا.
- أوزان الدمج الافتراضية قيم تصميمية، لم تُضبط على بيانات حقيقية.
- قفل محاولات الدخول الفاشلة محفوظ في ذاكرة العملية فقط (يتصفّر عند إعادة التشغيل ولا يُشارك بين عمليات متعددة).
- ملف النموذج `artifacts/model_bundle.joblib` بصيغة pickle: لا تحمّل إلا ملفًا أنتجه تطبيقك.
