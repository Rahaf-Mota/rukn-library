"""Labelled SAMPLE dataset generator (Goodbooks-10k file layout).

What is real here: book titles, authors and publication years are real, publicly
known facts. The one-sentence descriptions and the shelf tags were written for this
project.

What is NOT real: every rating. Ratings are generated from a seeded taste model so
the recommenders have signal to learn from during development and testing.
average_rating and ratings_count are derived from those synthetic ratings.

Never present anything computed on this sample as real-world experimental evidence.
The real dataset is fetched with `python manage.py download` and replaces this
sample without any code change.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

SEED = 42

# title | authors | year | language | space-separated tags | description
_BOOKS = """
Atomic Habits | James Clear | 2018 | eng | self-help productivity habits personal-development success | A practical guide to building good habits and breaking bad ones through small daily changes.
The 7 Habits of Highly Effective People | Stephen R. Covey | 1989 | eng | self-help personal-development leadership business success | Principles of personal effectiveness, from taking initiative to renewing yourself.
Mindset | Carol S. Dweck | 2006 | eng | psychology self-help personal-development mindset | Explains how believing abilities can grow shapes learning, work and relationships.
Man's Search for Meaning | Viktor E. Frankl | 1946 | eng | psychology philosophy memoir history inspirational | A psychiatrist's memoir of the Nazi camps and the search for purpose that keeps people going.
The Power of Now | Eckhart Tolle | 1997 | eng | spirituality self-help mindfulness philosophy | A guide to living in the present moment as a path to calm and clarity.
Grit | Angela Duckworth | 2016 | eng | psychology self-help personal-development success | Argues that passion and perseverance predict success more than talent alone.
Deep Work | Cal Newport | 2016 | eng | productivity self-help business habits | Why focused, distraction-free work is rare and valuable, and how to cultivate it.
Start with Why | Simon Sinek | 2009 | eng | business leadership self-help | How great leaders and organizations inspire others by beginning with purpose.
How to Win Friends and Influence People | Dale Carnegie | 1936 | eng | self-help business communication classics | Classic advice on communication, persuasion and building relationships.
Think and Grow Rich | Napoleon Hill | 1937 | eng | self-help success business motivation | A classic of success literature built around thirteen principles of achievement.
The Subtle Art of Not Giving a F*ck | Mark Manson | 2016 | eng | self-help personal-development psychology humor | A blunt take on choosing what to care about and accepting limits.
The Alchemist | Paulo Coelho | 1988 | eng | fiction inspirational adventure spirituality philosophy classics | A shepherd travels from Spain to Egypt in search of a treasure and his personal legend.
Thinking, Fast and Slow | Daniel Kahneman | 2011 | eng | psychology science economics philosophy | Two systems of thought and the biases that shape our judgments and decisions.
Made to Stick | Chip Heath, Dan Heath | 2007 | eng | business communication psychology writing | Why some ideas survive and how to make messages memorable.
The Pragmatic Programmer | Andrew Hunt, David Thomas | 1999 | eng | programming technology computer-science software | Practical advice for software developers on craft, tools and habits.
Clean Code | Robert C. Martin | 2008 | eng | programming technology computer-science software | A handbook of writing readable, maintainable code.
A Mind for Numbers | Barbara Oakley | 2014 | eng | education learning science self-help | Learning techniques for maths and science, aimed at people who think they are bad at them.
Show Your Work! | Austin Kleon | 2014 | eng | writing self-help business design | Ten ways to share your creative process and get discovered.
The Lean Startup | Eric Ries | 2011 | eng | business entrepreneurship startups | A method for building startups through rapid experiments and validated learning.
Zero to One | Peter Thiel, Blake Masters | 2014 | eng | business entrepreneurship startups technology | Notes on startups and building companies that create something new.
Python Crash Course | Eric Matthes | 2015 | eng | programming technology computer-science education | A hands-on introduction to programming with Python through projects.
The Art of Learning | Josh Waitzkin | 2007 | eng | learning memoir self-help psychology | A chess prodigy and martial artist describes how he learns and performs.
Influence: The Psychology of Persuasion | Robert B. Cialdini | 1984 | eng | psychology business communication | Six principles that explain why people say yes.
Rich Dad Poor Dad | Robert T. Kiyosaki | 1997 | eng | finance business self-help economics | Personal finance lessons contrasting two different views of money.
The Psychology of Money | Morgan Housel | 2020 | eng | finance economics psychology business | Short stories about how people think about money and risk.
A Brief History of Time | Stephen Hawking | 1988 | eng | science physics astronomy space popular-science | An accessible tour of cosmology, black holes and the nature of time.
Cosmos | Carl Sagan | 1980 | eng | science astronomy space popular-science | A journey through the universe and humanity's place in it.
The Selfish Gene | Richard Dawkins | 1976 | eng | science biology evolution popular-science | Evolution seen from the gene's point of view.
Sapiens | Yuval Noah Harari | 2011 | eng | history anthropology science popular-science | A sweeping history of humankind from the Stone Age to the present.
Homo Deus | Yuval Noah Harari | 2015 | eng | history technology science philosophy | Explores how technology and data might reshape humanity's future.
The Gene: An Intimate History | Siddhartha Mukherjee | 2016 | eng | science biology history popular-science | The history of genetics and what it means for families and medicine.
Astrophysics for People in a Hurry | Neil deGrasse Tyson | 2017 | eng | science astronomy space physics popular-science | A short, readable tour of the universe's biggest ideas.
Life 3.0 | Max Tegmark | 2017 | eng | artificial-intelligence technology science philosophy | Being human in the age of artificial intelligence.
Superintelligence | Nick Bostrom | 2014 | eng | artificial-intelligence technology philosophy science | A look at the risks and strategies if machines surpass human intelligence.
The Innovators | Walter Isaacson | 2014 | eng | technology history biography computer-science | The people who created the computer and the internet.
The Martian | Andy Weir | 2011 | eng | science-fiction fiction adventure survival space science | An astronaut stranded on Mars must survive using science and ingenuity.
Dune | Frank Herbert | 1965 | eng | science-fiction fiction classics adventure fantasy space | A desert planet, a prized resource and a young heir caught in a struggle for power.
1984 | George Orwell | 1949 | eng | dystopian classics fiction science-fiction politics | A dystopian novel about surveillance, propaganda and the loss of truth.
Foundation | Isaac Asimov | 1951 | eng | science-fiction classics fiction space | A mathematician tries to shorten a coming dark age of a galactic empire.
Ender's Game | Orson Scott Card | 1985 | eng | science-fiction fiction young-adult adventure | A gifted child is trained to command humanity's fleet against an alien threat.
The Hitchhiker's Guide to the Galaxy | Douglas Adams | 1979 | eng | science-fiction humor fiction classics adventure | A comic road trip across space after Earth is demolished.
Neuromancer | William Gibson | 1984 | eng | science-fiction fiction classics technology | A washed-up hacker is hired for a final job in a neon-lit digital underworld.
Brave New World | Aldous Huxley | 1932 | eng | dystopian classics fiction science-fiction philosophy | A future society engineered for comfort and conformity.
Fahrenheit 451 | Ray Bradbury | 1953 | eng | dystopian classics fiction science-fiction | A fireman in a society that burns books begins to question his job.
Frankenstein | Mary Shelley | 1818 | eng | classics fiction science-fiction horror | A scientist's creation turns against him in a classic of gothic science fiction.
The Hobbit | J.R.R. Tolkien | 1937 | eng | fantasy adventure classics fiction young-adult | A reluctant hobbit joins a company of dwarves to reclaim a treasure guarded by a dragon.
The Fellowship of the Ring | J.R.R. Tolkien | 1954 | eng | fantasy adventure classics fiction epic-fantasy | A small group sets out to destroy a ring that could doom Middle-earth.
Harry Potter and the Sorcerer's Stone | J.K. Rowling | 1997 | eng | fantasy young-adult fiction adventure magic | A boy discovers he is a wizard and starts at a school of magic.
The Hunger Games | Suzanne Collins | 2008 | eng | dystopian young-adult science-fiction adventure fiction survival | In a dystopian nation a teenager volunteers for a televised fight to the death.
Treasure Island | Robert Louis Stevenson | 1883 | eng | adventure classics fiction young-adult | A boy, a map and a crew of pirates on a hunt for buried treasure.
The Count of Monte Cristo | Alexandre Dumas | 1844 | eng | classics adventure historical-fiction fiction | A wrongly imprisoned sailor escapes and plans an elaborate revenge.
Jurassic Park | Michael Crichton | 1990 | eng | science-fiction thriller adventure fiction survival | A theme park of cloned dinosaurs turns into a fight for survival.
The Da Vinci Code | Dan Brown | 2003 | eng | thriller mystery fiction suspense | A symbologist races to solve a murder and an ancient secret.
And Then There Were None | Agatha Christie | 1939 | eng | mystery crime classics fiction suspense detective | Ten strangers on an island are killed one by one.
Gone Girl | Gillian Flynn | 2012 | eng | thriller mystery fiction crime suspense | A wife disappears and her husband becomes the prime suspect.
The Girl with the Dragon Tattoo | Stieg Larsson | 2005 | eng | mystery thriller crime fiction suspense | A journalist and a hacker investigate a decades-old disappearance.
Murder on the Orient Express | Agatha Christie | 1934 | eng | mystery crime classics fiction detective | Detective Poirot investigates a murder on a snowbound train.
Life of Pi | Yann Martel | 2001 | eng | adventure fiction survival fantasy philosophy | A boy survives a shipwreck on a lifeboat with a Bengal tiger.
Into the Wild | Jon Krakauer | 1996 | eng | adventure biography survival nature | The true story of a young man who walked into the Alaskan wilderness.
The Hound of the Baskervilles | Arthur Conan Doyle | 1902 | eng | mystery detective classics fiction crime | Sherlock Holmes investigates a legend of a spectral hound.
Around the World in Eighty Days | Jules Verne | 1872 | eng | adventure classics fiction | A gentleman bets he can circle the globe in eighty days.
Pride and Prejudice | Jane Austen | 1813 | eng | romance classics fiction love-story historical-fiction | Elizabeth Bennet and Mr Darcy navigate pride, class and misjudgment.
Jane Eyre | Charlotte Bronte | 1847 | eng | classics romance fiction historical-fiction | An orphaned governess finds love and independence in a mysterious house.
The Notebook | Nicholas Sparks | 1996 | eng | romance fiction love-story | An elderly man reads a love story to a woman with memory loss.
Me Before You | Jojo Moyes | 2012 | eng | romance fiction contemporary drama | A caregiver and the man she looks after change each other's lives.
Outlander | Diana Gabaldon | 1991 | eng | romance historical-fiction fantasy fiction adventure | A nurse is swept from 1945 to eighteenth-century Scotland.
The Fault in Our Stars | John Green | 2012 | eng | romance young-adult fiction contemporary drama | Two teenagers meet in a cancer support group and fall in love.
Wuthering Heights | Emily Bronte | 1847 | eng | classics romance fiction | A stormy love and revenge story on the Yorkshire moors.
Anna Karenina | Leo Tolstoy | 1878 | eng | classics romance fiction historical-fiction world-literature | A married aristocrat's affair and its consequences in Russian society.
Love in the Time of Cholera | Gabriel Garcia Marquez | 1985 | eng | romance fiction classics literary-fiction love-story | A lifetime of waiting for a first love.
The Time Traveler's Wife | Audrey Niffenegger | 2003 | eng | romance fiction science-fiction love-story | A love story complicated by a husband who time-travels involuntarily.
Eleanor Oliphant Is Completely Fine | Gail Honeyman | 2017 | eng | fiction contemporary feel-good heartwarming | A lonely woman slowly opens up to friendship.
The Kite Runner | Khaled Hosseini | 2003 | eng | fiction historical-fiction drama family | Friendship, guilt and redemption from Kabul to California.
To Kill a Mockingbird | Harper Lee | 1960 | eng | classics fiction historical-fiction drama coming-of-age | A young girl watches her lawyer father defend a Black man in the American South.
The Great Gatsby | F. Scott Fitzgerald | 1925 | eng | classics fiction romance literary-fiction | A millionaire's pursuit of a lost love in Jazz Age New York.
The Book Thief | Markus Zusak | 2005 | eng | historical-fiction young-adult fiction war drama | A girl steals books in Nazi Germany while Death narrates.
Little Women | Louisa May Alcott | 1868 | eng | classics fiction young-adult family coming-of-age | Four sisters grow up in Civil War-era New England.
One Hundred Years of Solitude | Gabriel Garcia Marquez | 1967 | eng | classics fiction literary-fiction fantasy family | Seven generations of the Buendia family in the town of Macondo.
Norwegian Wood | Haruki Murakami | 1987 | eng | fiction romance literary-fiction coming-of-age | A student looks back on love and loss in 1960s Tokyo.
The Catcher in the Rye | J.D. Salinger | 1951 | eng | classics fiction coming-of-age young-adult | A teenager wanders New York after leaving his prep school.
Crime and Punishment | Fyodor Dostoevsky | 1866 | eng | classics fiction crime philosophy psychology world-literature | A poor student commits murder and is consumed by guilt.
The Little Prince | Antoine de Saint-Exupery | 1943 | eng | classics childrens fiction philosophy feel-good | A pilot meets a small prince who has travelled between planets.
Anne of Green Gables | L.M. Montgomery | 1908 | eng | classics childrens fiction young-adult heartwarming cozy | A spirited orphan finds a home on Prince Edward Island.
The Wind in the Willows | Kenneth Grahame | 1908 | eng | classics childrens fiction nature cozy | Gentle adventures of a mole, a rat, a toad and a badger along the river.
Walden | Henry David Thoreau | 1854 | eng | nature philosophy classics memoir mindfulness | Reflections on simple living in a cabin by a pond.
The Secret Garden | Frances Hodgson Burnett | 1911 | eng | classics childrens fiction nature cozy heartwarming | A lonely girl restores a hidden garden and the people around it.
Winnie-the-Pooh | A.A. Milne | 1926 | eng | childrens classics fiction cozy feel-good | Gentle stories of a bear and his friends in the Hundred Acre Wood.
A Man Called Ove | Fredrik Backman | 2012 | eng | fiction contemporary feel-good heartwarming | A grumpy widower's life changes when new neighbours move in.
The Midnight Library | Matt Haig | 2020 | eng | fiction fantasy feel-good philosophy contemporary | Between life and death, a woman tries the lives she might have lived.
The Tao of Pooh | Benjamin Hoff | 1982 | eng | philosophy spirituality mindfulness relaxing | Taoist ideas explained through Winnie-the-Pooh.
Siddhartha | Hermann Hesse | 1922 | eng | classics fiction philosophy spirituality | A young man's spiritual journey in ancient India.
The Little Book of Hygge | Meik Wiking | 2016 | eng | cozy relaxing feel-good self-help | The Danish way of coziness and everyday contentment.
Milk and Honey | Rupi Kaur | 2014 | eng | poetry contemporary love | Short poems about love, loss and healing.
The Prophet | Kahlil Gibran | 1923 | eng | poetry philosophy spirituality classics wisdom | Prose poems on love, work, joy and sorrow.
Guns, Germs, and Steel | Jared Diamond | 1997 | eng | history anthropology science world-history | Why some societies came to dominate others.
The Diary of a Young Girl | Anne Frank | 1947 | eng | history biography memoir war classics | A teenager's diary written while hiding from the Nazis.
A People's History of the United States | Howard Zinn | 1980 | eng | history politics | American history told from the viewpoint of ordinary people.
SPQR | Mary Beard | 2015 | eng | history ancient-history | A new history of ancient Rome.
The Silk Roads | Peter Frankopan | 2015 | eng | history world-history culture | World history told through the trade routes of Asia.
Team of Rivals | Doris Kearns Goodwin | 2005 | eng | history biography politics | Lincoln and the rivals he brought into his cabinet.
Long Walk to Freedom | Nelson Mandela | 1994 | eng | biography memoir history politics | The autobiography of South Africa's anti-apartheid leader.
Persepolis | Marjane Satrapi | 2000 | eng | memoir graphic-novels history biography | A graphic memoir of growing up during the Iranian revolution.
A History of the Arab Peoples | Albert Hourani | 1991 | eng | history culture arab | A survey of Arab societies from the rise of Islam to the modern era.
The Rise and Fall of the Third Reich | William L. Shirer | 1960 | eng | history war politics | A narrative history of Nazi Germany.
ثلاثية غرناطة | رضوى عاشور | 1994 | ara | arabic-literature historical-fiction fiction history culture | رواية تتبع أسرة أندلسية في غرناطة بعد سقوطها وما تلاه من تهجير.
عزازيل | يوسف زيدان | 2008 | ara | arabic-literature historical-fiction fiction history philosophy | رواية عن راهب في القرن الخامس الميلادي ورحلته بين مصر وسوريا.
عمارة يعقوبيان | علاء الأسواني | 2002 | ara | arabic-literature fiction drama contemporary | رواية تتقاطع فيها حياة سكان عمارة في وسط القاهرة.
الأيام | طه حسين | 1929 | ara | arabic-literature biography memoir classics | السيرة الذاتية للكاتب منذ طفولته في الريف حتى دراسته.
زقاق المدق | نجيب محفوظ | 1947 | ara | arabic-literature classics fiction historical-fiction drama | حياة سكان زقاق في القاهرة القديمة خلال الحرب العالمية الثانية.
ثرثرة فوق النيل | نجيب محفوظ | 1966 | ara | arabic-literature classics fiction drama | مجموعة أصدقاء على عوامة في النيل تهرب من الواقع.
أولاد حارتنا | نجيب محفوظ | 1959 | ara | arabic-literature classics fiction philosophy | رواية رمزية عن حارة تتعاقب فيها الأجيال والشخصيات الكبرى.
مدن الملح | عبد الرحمن منيف | 1984 | ara | arabic-literature historical-fiction fiction history politics | ملحمة روائية عن تحول الجزيرة العربية بعد اكتشاف النفط.
موسم الهجرة إلى الشمال | الطيب صالح | 1966 | ara | arabic-literature classics fiction literary-fiction | عودة شاب سوداني من أوروبا ولقاؤه برجل غامض في قريته.
رجال في الشمس | غسان كنفاني | 1963 | ara | arabic-literature classics fiction history politics | ثلاثة لاجئين فلسطينيين يحاولون الوصول إلى الكويت.
ساق البامبو | سعود السنعوسي | 2012 | ara | arabic-literature fiction family drama contemporary | رواية عن شاب كويتي فلبيني يبحث عن هويته.
يوتوبيا | أحمد خالد توفيق | 2008 | ara | arabic-literature dystopian science-fiction fiction thriller | رواية ديستوبية تصوّر مصر المستقبل المنقسمة بين طبقتين.
الحرافيش | نجيب محفوظ | 1977 | ara | arabic-literature classics fiction drama | ملحمة عن عائلة في حارة مصرية عبر أجيال متتابعة.
اللص والكلاب | نجيب محفوظ | 1961 | ara | arabic-literature classics fiction crime drama | رجل يخرج من السجن ساعيًا للانتقام ممن خانوه.
ذاكرة الجسد | أحلام مستغانمي | 1993 | ara | arabic-literature romance fiction love-story | قصة حب بين رسّام جزائري وفتاة تصغره سنًا.
الأسود يليق بك | أحلام مستغانمي | 2012 | ara | arabic-literature romance fiction love-story | رواية عن امرأة تواجه الحب والفقد بعد فاجعة.
كليلة ودمنة | ابن المقفع | | ara | arabic-literature classics wisdom philosophy fiction | حكايات على ألسنة الحيوان تحمل حكمًا ونصائح في السياسة والحياة.
مقدمة ابن خلدون | ابن خلدون | 1377 | ara | arabic-literature history philosophy classics culture | مدخل لدراسة التاريخ والعمران والاجتماع البشري.
لا تحزن | عائض القرني | | ara | arabic-literature self-help spirituality motivation | كتاب يقدّم نصائح إيمانية ونفسية للتعامل مع الهم والحزن.
ألف ليلة وليلة | مجهول | | ara | arabic-literature classics fiction fantasy adventure | مجموعة حكايات شعبية تتخللها حكاية شهرزاد وشهريار.
قواعد العشق الأربعون | إليف شافاق | 2009 | ara | romance fiction spirituality historical-fiction | رواية تتقاطع فيها قصة معاصرة مع لقاء جلال الدين الرومي وشمس التبريزي.
قنديل أم هاشم | يحيى حقي | 1944 | ara | arabic-literature classics fiction culture drama | رواية عن طبيب عائد من أوروبا يواجه الموروث الشعبي والعلم في حي السيدة زينب.
عصفور من الشرق | توفيق الحكيم | 1938 | ara | arabic-literature classics fiction philosophy romance | رواية عن شاب مصري يدرس في باريس ويتأمل الفرق بين الشرق والغرب.
بين القصرين | نجيب محفوظ | 1956 | ara | arabic-literature classics fiction historical-fiction family history | الجزء الأول من الثلاثية، يصور أسرة قاهرية في ثورة 1919.
"""

# Synthetic "taste archetypes": a user favours books whose tags overlap with these sets.
ARCHETYPES = {
    "growth": {"self-help", "productivity", "psychology", "business", "spirituality", "habits", "success"},
    "scifi": {"science-fiction", "science", "technology", "artificial-intelligence", "space", "dystopian"},
    "thrill": {"mystery", "thriller", "crime", "adventure", "detective", "suspense", "survival"},
    "fantasy": {"fantasy", "young-adult", "magic", "adventure", "epic-fantasy"},
    "romance": {"romance", "drama", "contemporary", "love-story", "feel-good", "heartwarming"},
    "classics": {"classics", "literary-fiction", "philosophy", "world-literature"},
    "history": {"history", "biography", "politics", "anthropology", "memoir", "world-history", "culture"},
    "arabic": {"arabic-literature"},
    "cozy": {"cozy", "feel-good", "childrens", "heartwarming", "poetry", "nature", "relaxing"},
}

NOISE_TAGS = {"to-read": 4800, "favorites": 900, "owned": 400, "currently-reading": 300}


def parse_books() -> list[dict]:
    rows = []
    for line in _BOOKS.strip().splitlines():
        title, authors, year, lang, tags, desc = [p.strip() for p in line.split("|", 5)]
        rows.append({
            "title": title,
            "authors": authors,
            "year": int(year) if year else None,
            "language_code": lang,
            "tags": tags.split(),
            "description": desc,
        })
    return rows


def generate(out_dir: str | Path, n_users: int = 500, seed: int = SEED) -> dict:
    """Write books.csv, ratings.csv, book_tags.csv, tags.csv, data_source.json into out_dir."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    books = parse_books()
    n_books = len(books)

    # --- books: some descriptions are dropped on purpose to exercise missing-metadata handling
    for i, b in enumerate(books):
        b["book_id"] = i + 1
        b["goodreads_book_id"] = 1000 + i + 1
        if i % 19 == 0:
            b["description"] = ""

    # --- synthetic ratings -------------------------------------------------------------
    popularity = rng.lognormal(mean=0.0, sigma=0.9, size=n_books)
    quality = rng.normal(0.0, 0.35, size=n_books)
    arche_names = list(ARCHETYPES)
    book_tags = [set(b["tags"]) for b in books]
    affinity_cache = {
        name: np.array([min(1.0, len(tags & ARCHETYPES[name]) / 3.0) for tags in book_tags])
        for name in arche_names
    }

    rating_rows = []
    for user_id in range(1, n_users + 1):
        k = int(rng.choice([1, 2, 2, 3]))
        chosen = list(rng.choice(arche_names, size=k, replace=False))
        affinity = np.max([affinity_cache[a] for a in chosen], axis=0)
        n_ratings = int(np.clip(rng.lognormal(mean=3.0, sigma=0.7), 1, 70))
        if user_id % 25 == 0:  # a few deliberately cold users
            n_ratings = int(rng.integers(1, 3))
        weights = np.sqrt(popularity) * (0.15 + 1.5 * affinity)
        weights = weights / weights.sum()
        picked = rng.choice(n_books, size=min(n_ratings, n_books), replace=False, p=weights)
        user_bias = rng.normal(0.2, 0.35)
        for idx in picked:
            raw = 3.0 + 1.2 * affinity[idx] + quality[idx] + user_bias + rng.normal(0, 0.7)
            rating_rows.append((user_id, int(idx) + 1, int(np.clip(round(raw), 1, 5))))

    ratings = pd.DataFrame(rating_rows, columns=["user_id", "book_id", "rating"])
    stats = ratings.groupby("book_id")["rating"].agg(["mean", "count"])

    books_df = pd.DataFrame([{
        "book_id": b["book_id"],
        "goodreads_book_id": b["goodreads_book_id"],
        "authors": b["authors"],
        "original_publication_year": b["year"],
        "title": b["title"],
        "language_code": b["language_code"],
        "average_rating": round(float(stats["mean"].get(b["book_id"], np.nan)), 2)
        if b["book_id"] in stats.index else np.nan,
        "ratings_count": int(stats["count"].get(b["book_id"], 0)),
        "image_url": "",
        "description": b["description"],
    } for b in books])

    # --- tags in the Goodbooks layout (book_tags.csv + tags.csv) -----------------------
    vocab = sorted({t for b in books for t in b["tags"]} | set(NOISE_TAGS))
    tag_id = {t: i + 1 for i, t in enumerate(vocab)}
    bt_rows = []
    for b in books:
        for rank, tag in enumerate(b["tags"]):
            bt_rows.append((b["goodreads_book_id"], tag_id[tag], int(rng.integers(300, 900) // (rank + 1)) + 20))
        for tag, base in NOISE_TAGS.items():
            if tag == "to-read" or rng.random() < 0.5:
                bt_rows.append((b["goodreads_book_id"], tag_id[tag], int(base * rng.uniform(0.5, 1.5))))
    book_tags_df = pd.DataFrame(bt_rows, columns=["goodreads_book_id", "tag_id", "count"])
    tags_df = pd.DataFrame({"tag_id": [tag_id[t] for t in vocab], "tag_name": vocab})

    books_df.to_csv(out / "books.csv", index=False)
    ratings.to_csv(out / "ratings.csv", index=False)
    book_tags_df.to_csv(out / "book_tags.csv", index=False)
    tags_df.to_csv(out / "tags.csv", index=False)
    info = {
        "kind": "khater",
        "name": "Horoof SAMPLE data (synthetic ratings, not real)",
        "synthetic_ratings": True,
        "seed": seed,
        "generator": "horoof.khater_data",
        "n_books": n_books,
        "n_users": n_users,
        "n_ratings": int(len(ratings)),
    }
    (out / "data_source.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "README.md").write_text(
        "# SAMPLE data - not real\n\n"
        "Titles, authors and years are real public facts; descriptions and shelf tags were written for this "
        "project; **all ratings are synthetic** (seeded taste model, see `horoof/sample_data.py`).\n"
        "Use it to develop and test the pipeline only. Results computed on it are not experimental evidence.\n"
        "Replace it with the real Goodbooks-10k files via `python manage.py download`.\n",
        encoding="utf-8",
    )
    return info
