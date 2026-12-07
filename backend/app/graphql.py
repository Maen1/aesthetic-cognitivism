import asyncio
from datetime import datetime, timezone
import math
import re
from typing import List, Optional
from bson import ObjectId
import strawberry
from strawberry.types import Info

from .database import (
    criticism_collection,
    word_collection,
    corpus_metadata_collection,
    artists_index_collection,
    tokenize_artist_name,
)
from .schema import (
    Criticism,
    CriticismSearchResult,
    FilterMetadata,
    ArtistPercentage,
    ConceptSnippet,
    ContextSnippet,
    WordCount,
    CountByArtist,
    CountByCategory,
    CountByYear,
    CountByConcept,
    CountBySentiment,
    SnippetsByArtist,
    ConceptItem
)


PRIMARY_CATEGORIES = [
    "Theater & Drama",
    "Concerts & Music",
    "Art & Exhibitions",
    "Films & Cinema",
    "Opera",
    "Dance & Ballet",
    "Poetry & Literature",
    "Television & Radio",
    "Multiple / Other"
]

PRIMARY_SENTIMENTS = [
    "Positive",
    "Neutral",
    "Negative",
    "Mixed"
]

_corpus_totals_cache = None
_artists_index_ready = False


async def resolve_artist_filter(artist_query: str, max_artists: int = 60) -> dict:
    """
    Resolve a partial or full artist query into an indexed ArtistsList $in filter
    using the lightweight artists_index collection, falling back to regex if not built yet.
    """
    global _artists_index_ready
    clean_art = artist_query.strip()
    if not clean_art:
        return {}

    if not _artists_index_ready:
        try:
            doc = await artists_index_collection.find_one({}, {"_id": 1})
            if doc is not None:
                _artists_index_ready = True
        except Exception:
            pass

    if _artists_index_ready:
        tokens = tokenize_artist_name(clean_art)
        if tokens:
            idx_clauses = []
            for tok in tokens[:-1]:
                idx_clauses.append({"tokens": tok})
            last_tok = tokens[-1]
            if len(last_tok) >= 2:
                idx_clauses.append({"tokens": {"$regex": f"^{re.escape(last_tok)}"}})
            else:
                idx_clauses.append({"tokens": last_tok})

            idx_query = {"$and": idx_clauses} if len(idx_clauses) > 1 else idx_clauses[0]
            candidates = await (
                artists_index_collection.find(idx_query, {"_id": 1, "lower": 1})
                .sort([("count", -1)])
                .limit(150)
                .to_list(length=150)
            )
            q_lower = clean_art.lower()
            matched = [c["_id"] for c in candidates if q_lower in (c.get("lower") or "")]
            if not matched and len(tokens) > 1:
                matched = [c["_id"] for c in candidates]
            matched = matched[:max_artists]
            if not matched:
                return {"_id": "__NO_ARTIST_MATCH__"}
            return {"ArtistsList": {"$in": matched}}

    return {"ArtistsList": {"$regex": re.escape(clean_art), "$options": "i"}}


def build_year_epoch_filter(start_year: Optional[int], end_year: Optional[int]) -> Optional[dict]:
    """Convert inclusive year bounds into UTC millisecond DateEpoch bounds for compound index range scans."""
    epoch_filter = {}
    if start_year is not None:
        epoch_filter["$gte"] = datetime(int(start_year), 1, 1, tzinfo=timezone.utc).timestamp() * 1000.0
    if end_year is not None:
        epoch_filter["$lte"] = datetime(int(end_year), 12, 31, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1000.0
    return {"DateEpoch": epoch_filter} if epoch_filter else None


def wants_full_text_fields(info: Optional[Info]) -> bool:
    """Return True if the GraphQL query requested fullText, text, or extractedText on searchCriticisms.items."""
    if info is None or not getattr(info, "selected_fields", None):
        return True
    try:
        for root_field in info.selected_fields:
            for sub in getattr(root_field, "selections", []) or []:
                if getattr(sub, "name", None) == "items":
                    item_names = {getattr(f, "name", "") for f in getattr(sub, "selections", []) or []}
                    return bool(item_names & {"fullText", "text", "extractedText"})
    except Exception:
        return True
    return False


def compile_text_patterns(query_str: str) -> list[re.Pattern]:
    """Compile case-insensitive word/phrase regexes approximating MongoDB $text AND/phrase semantics."""
    phrases = re.findall(r'"([^"]+)"', query_str)
    remainder = re.sub(r'"[^"]+"', ' ', query_str)
    terms = [t for t in re.findall(r"\w+", remainder) if t]
    patterns = [re.compile(r"\b" + re.escape(p.strip()) + r"\b", re.IGNORECASE) for p in phrases if p.strip()]
    patterns.extend(re.compile(r"\b" + re.escape(t) + r"\b", re.IGNORECASE) for t in terms)
    return patterns


async def get_corpus_totals() -> dict:
    global _corpus_totals_cache
    if _corpus_totals_cache is not None:
        return _corpus_totals_cache
    try:
        doc = await corpus_metadata_collection.find_one({"_id": "corpus_totals"})
        if doc:
            _corpus_totals_cache = {
                "years": {int(k) if str(k).isdigit() else k: v for k, v in (doc.get("records_by_year") or {}).items()},
                "categories": doc.get("records_by_category") or {},
                "sentiments": doc.get("records_by_sentiment") or {},
                "total_criticisms": doc.get("total_criticisms") or 0
            }
        else:
            _corpus_totals_cache = {
                "years": {},
                "categories": {},
                "sentiments": {},
                "total_criticisms": 0
            }
    except Exception as e:
        print(f"Warning: Failed to load corpus_metadata: {e}")
        _corpus_totals_cache = {
            "years": {},
            "categories": {},
            "sentiments": {},
            "total_criticisms": 0
        }
    return _corpus_totals_cache


async def get_category_year_totals() -> dict:
    corpus_totals = await get_corpus_totals()
    if "category_years" in corpus_totals and corpus_totals["category_years"]:
        return corpus_totals["category_years"]

    try:
        doc = await corpus_metadata_collection.find_one({"_id": "category_year_totals"})
        if doc and doc.get("totals"):
            corpus_totals["category_years"] = doc["totals"]
            return corpus_totals["category_years"]

        pipeline = [
            {"$match": {"Year": {"$ne": None}, "PrimaryCategory": {"$ne": None}}},
            {"$group": {
                "_id": {"category": "$PrimaryCategory", "year": "$Year"},
                "count": {"$sum": 1}
            }}
        ]
        cursor = criticism_collection.aggregate(pipeline)
        items = await cursor.to_list(length=None)
        cat_year_map = {}
        for it in items:
            cat = it["_id"].get("category")
            yr = it["_id"].get("year")
            cnt = it.get("count", 0)
            if cat and yr is not None:
                cat_year_map[f"{cat}_{yr}"] = cnt

        await corpus_metadata_collection.update_one(
            {"_id": "category_year_totals"},
            {"$set": {"totals": cat_year_map}},
            upsert=True
        )
        corpus_totals["category_years"] = cat_year_map
        return cat_year_map
    except Exception as e:
        print(f"Warning: Failed to load category_year_totals: {e}")
        return {}


def map_to_primary_category(cat: str) -> str:
    """
    Map raw category string to one of the 9 Primary Canonical Categories.
    """
    if not cat:
        return "Multiple / Other"
    c = str(cat).strip().lower()
    if "theater" in c or "theatre" in c or "drama" in c or "play" in c:
        return "Theater & Drama"
    if "concert" in c or "music" in c or "rock" in c or "jazz" in c or "orchestra" in c or "band" in c or "cabaret" in c:
        return "Concerts & Music"
    if "art" in c or "exhibit" in c or "museum" in c or "gallery" in c or "sculpture" in c or "paint" in c:
        return "Art & Exhibitions"
    if "film" in c or "movie" in c or "cinema" in c:
        return "Films & Cinema"
    if "opera" in c or "operetta" in c:
        return "Opera"
    if "dance" in c or "ballet" in c:
        return "Dance & Ballet"
    if "poet" in c or "lit" in c or "book" in c or "novel" in c or "fiction" in c:
        return "Poetry & Literature"
    if "tv" in c or "tele" in c or "radio" in c or "broadcast" in c:
        return "Television & Radio"
    return "Multiple / Other"


def map_to_primary_sentiment(sent: str) -> str:
    """
    Map raw sentiment string to one of the 4 Primary Sentiments.
    """
    if not sent:
        return "Neutral"
    s = str(sent).strip().lower()
    if ("pos" in s and "neg" in s) or "mix" in s:
        return "Mixed"
    if "pos" in s:
        return "Positive"
    if "neg" in s:
        return "Negative"
    return "Neutral"


def map_category_to_regex(cat: str) -> str:
    """
    Map broad category groups to regex patterns matching raw DB categories.
    """
    c = cat.strip().lower()
    if "theater" in c or "drama" in c or "play" in c:
        return r"(theater|theatre|drama|play)"
    if "concert" in c or "music" in c:
        return r"(concert|music|rock|jazz|orchestra|band|cabaret)"
    if "art" in c or "exhibit" in c or "museum" in c or "gallery" in c:
        return r"(art|exhibit|museum|gallery|sculpture|paint)"
    if "film" in c or "cinema" in c or "movie" in c:
        return r"(film|movie|cinema)"
    if "opera" in c:
        return r"(opera|operetta)"
    if "dance" in c or "ballet" in c:
        return r"(dance|ballet)"
    if "poet" in c or "lit" in c or "book" in c:
        return r"(poet|literature|book|novel|fiction)"
    if "tv" in c or "tele" in c or "radio" in c:
        return r"(television|tv|radio|broadcast)"
    if "multiple" in c or "other" in c:
        return r"(multiple|various|unknown)"
    return re.escape(cat.strip())


def map_sentiment_to_regex(sent: str) -> str:
    """
    Map broad sentiment groups to regex patterns matching raw DB sentiments.
    """
    s = sent.strip().lower()
    if s == "positive":
        return r"^(positive|generally positive)$"
    if s == "neutral":
        return r"^(neutral|melancholic/neutral)$"
    if s == "negative":
        return r"^(negative|generally negative|melancholic/negative)$"
    if s == "mixed":
        return r"(mixed|positive.*negative|negative.*positive)"
    return re.escape(sent.strip())


def map_to_criticism(doc: dict) -> Criticism:
    """
    Map raw MongoDB criticism document to Criticism GraphQL type with safe fallbacks.
    """
    doc_id = str(doc.get("_id") or doc.get("Id") or doc.get("id") or "")
    author = doc.get("Author") or doc.get("author")
    title = doc.get("Title") or doc.get("title") or "Untitled"
    publication = doc.get("Publication") or doc.get("publication")

    # Dates
    date_val = doc.get("DateStr") or doc.get("Date") or doc.get("date")
    date_str = str(date_val) if date_val is not None else None
    date_epoch = doc.get("DateEpoch")
    if date_epoch is None and isinstance(doc.get("Date"), (int, float)):
        date_epoch = float(doc.get("Date"))

    year = doc.get("Year")
    if year is None and date_str:
        yr_match = re.search(r'\b(17|18|19|20)\d{2}\b', date_str)
        if yr_match:
            year = int(yr_match.group(0))

    place = doc.get("Place") or doc.get("place")
    full_text = doc.get("Full_text") or doc.get("full_text") or doc.get("text") or ""
    extracted_text = doc.get("extracted_text") or doc.get("Extracted_text") or ""
    url = doc.get("URL") or doc.get("url")
    category = doc.get("Category") or doc.get("category") or "Uncategorized"
    sentiment = doc.get("Sentiment") or doc.get("sentiment") or "Neutral"
    source = doc.get("Source") or doc.get("source") or "Gale"
    summary = doc.get("Summary") or doc.get("summary") or ""

    # Artist percentages
    artist_percentages = []
    raw_artists = doc.get("LLM_Artists_Percentages") or doc.get("artist_percentages") or {}
    if isinstance(raw_artists, dict):
        for artist_name, pct in raw_artists.items():
            if artist_name and str(artist_name).strip():
                try:
                    artist_percentages.append(
                        ArtistPercentage(artist=str(artist_name).strip(), percentage=float(pct))
                    )
                except (ValueError, TypeError):
                    artist_percentages.append(
                        ArtistPercentage(artist=str(artist_name).strip(), percentage=0.0)
                    )
    elif isinstance(raw_artists, list):
        for item in raw_artists:
            if isinstance(item, dict) and "artist" in item:
                artist_percentages.append(
                    ArtistPercentage(artist=str(item["artist"]), percentage=float(item.get("percentage", 0.0)))
                )

    # Found concepts
    raw_concepts = doc.get("Found_Concepts") or doc.get("found_concepts") or []
    found_concepts = [str(c).strip() for c in raw_concepts if c and str(c).strip()] if isinstance(raw_concepts, list) else []

    # Concept snippets
    concept_snippets = []
    raw_snippets = doc.get("Concept_Snippets") or doc.get("concept_snippets") or {}
    if isinstance(raw_snippets, dict):
        for concept_name, snips in raw_snippets.items():
            if concept_name and str(concept_name).strip():
                snippet_list = [str(s).strip() for s in snips if s and str(s).strip()] if isinstance(snips, list) else [str(snips).strip()]
                concept_snippets.append(
                    ConceptSnippet(concept=str(concept_name).strip(), snippets=snippet_list)
                )

    return Criticism(
        id=doc_id,
        author=str(author).strip() if author else None,
        title=str(title).strip() if title else "Untitled",
        publication=str(publication).strip() if publication else None,
        date=date_str,
        date_epoch=float(date_epoch) if date_epoch is not None else None,
        year=int(year) if year is not None else None,
        place=str(place).strip() if place else None,
        text=str(full_text),
        full_text=str(full_text),
        extracted_text=str(extracted_text),
        url=str(url) if url else None,
        category=str(category).strip(),
        sentiment=str(sentiment).strip(),
        source=str(source).strip(),
        summary=str(summary).strip(),
        artist_percentages=artist_percentages,
        found_concepts=found_concepts,
        concept_snippets=concept_snippets
    )


async def aggregate_filtered_word_count(
    word: str,
    clean_cat: Optional[str],
    clean_art: Optional[str],
    corpus_totals: dict,
    cat_year_totals: dict
) -> WordCount:
    match_conditions = [{"Found_Concepts": word}]
    if clean_cat:
        if clean_cat in PRIMARY_CATEGORIES:
            match_conditions.append({"PrimaryCategory": clean_cat})
        else:
            match_conditions.append({
                "$or": [
                    {"PrimaryCategory": clean_cat},
                    {"Category": {"$regex": map_category_to_regex(clean_cat), "$options": "i"}}
                ]
            })

    if clean_art:
        art_filter = await resolve_artist_filter(clean_art)
        if art_filter:
            match_conditions.append(art_filter)

    match_stage = {"$and": match_conditions} if len(match_conditions) > 1 else match_conditions[0]

    pipeline = [
        {"$match": match_stage},
        {"$facet": {
            "total": [{"$count": "count"}],
            "years": [
                {"$match": {"Year": {"$ne": None}}},
                {"$group": {"_id": "$Year", "count": {"$sum": 1}}},
                {"$sort": {"_id": 1}}
            ],
            "categories": [
                {"$match": {"PrimaryCategory": {"$ne": None}}},
                {"$group": {"_id": "$PrimaryCategory", "count": {"$sum": 1}}}
            ],
            "sentiments": [
                {"$match": {"PrimarySentiment": {"$ne": None}}},
                {"$group": {"_id": "$PrimarySentiment", "count": {"$sum": 1}}}
            ],
            "artists": [
                {"$match": {"ArtistsList": {"$exists": True, "$ne": []}}},
                {"$project": {"ArtistsList": 1}},
                {"$unwind": "$ArtistsList"},
                {"$group": {"_id": "$ArtistsList", "count": {"$sum": 1}}},
                {"$sort": {"count": -1}},
                {"$limit": 15}
            ]
        }}
    ]

    snippet_cursor = criticism_collection.find(
        match_stage,
        {
            "Publication": 1,
            "Date": 1,
            "DateStr": 1,
            "DateEpoch": 1,
            "Year": 1,
            "Title": 1,
            "Author": 1,
            "Concept_Snippets": 1,
            "ArtistsList": 1
        }
    ).sort("DateEpoch", 1).limit(50)

    agg_task = criticism_collection.aggregate(pipeline).to_list(length=1)
    snip_task = snippet_cursor.to_list(length=50)

    agg_res, snippet_docs = await asyncio.gather(agg_task, snip_task)
    facet = agg_res[0] if agg_res else {}
    total_count = int(facet.get("total", [{}])[0].get("count", 0)) if facet.get("total") else 0

    c_years = corpus_totals.get("years", {})
    c_cats = corpus_totals.get("categories", {})
    c_sents = corpus_totals.get("sentiments", {})

    # 1. YearCounts
    year_counts = []
    for y_item in facet.get("years", []):
        yr_raw = y_item["_id"]
        yr_int = int(yr_raw) if str(yr_raw).isdigit() else 0
        cnt_val = float(y_item["count"])
        if clean_cat:
            tot_yr = cat_year_totals.get(f"{clean_cat}_{yr_int}", 0)
        else:
            tot_yr = c_years.get(yr_int, 0)

        norm_c = round((cnt_val / tot_yr) * 100, 3) if tot_yr > 0 else 0.0

        year_counts.append(CountByYear(
            year=yr_int,
            count=cnt_val,
            normalized_count=norm_c,
            total_records=tot_yr if tot_yr > 0 else None
        ))

    # 2. CategoryCounts
    canonical_category_counts = {cat: 0.0 for cat in PRIMARY_CATEGORIES}
    for c_item in facet.get("categories", []):
        cat_str = str(c_item["_id"])
        canonical_cat = map_to_primary_category(cat_str)
        canonical_category_counts[canonical_cat] = canonical_category_counts.get(canonical_cat, 0.0) + float(c_item["count"])

    category_counts = []
    for cat in PRIMARY_CATEGORIES:
        c_raw = round(canonical_category_counts.get(cat, 0.0), 1)
        pct_val = round((c_raw / total_count) * 100, 2) if total_count > 0 else 0.0
        tot_cat = c_cats.get(cat, 0)
        c_norm = round((c_raw / tot_cat) * 100, 3) if tot_cat > 0 else 0.0
        category_counts.append(CountByCategory(
            category=cat,
            count=pct_val,
            raw_count=c_raw,
            normalized_count=c_norm,
            total_records=tot_cat if tot_cat > 0 else None
        ))

    # 3. SentimentCounts
    canonical_sentiment_counts = {sent: 0.0 for sent in PRIMARY_SENTIMENTS}
    for s_item in facet.get("sentiments", []):
        sent_str = str(s_item["_id"])
        can_sent = map_to_primary_sentiment(sent_str)
        canonical_sentiment_counts[can_sent] = canonical_sentiment_counts.get(can_sent, 0.0) + float(s_item["count"])

    sentiment_counts = []
    for sent in PRIMARY_SENTIMENTS:
        s_raw = round(canonical_sentiment_counts.get(sent, 0.0), 1)
        pct_val = round((s_raw / total_count) * 100, 2) if total_count > 0 else 0.0
        tot_sent = c_sents.get(sent, 0)
        s_norm = round((s_raw / tot_sent) * 100, 3) if tot_sent > 0 else 0.0
        sentiment_counts.append(CountBySentiment(
            sentiment=sent,
            count=pct_val,
            raw_count=s_raw,
            normalized_count=s_norm,
            total_records=tot_sent if tot_sent > 0 else None
        ))

    # 4. ArtistCounts
    artist_counts = []
    for a_item in facet.get("artists", []):
        art_name = str(a_item["_id"])
        art_c = float(a_item["count"])
        pct = round((art_c / total_count) * 100, 2) if total_count > 0 else 0.0
        artist_counts.append(CountByArtist(
            artist=art_name,
            count=art_c,
            percentage=pct
        ))

    # 5. ArtistSnippets
    artist_snippets_dict = {}
    for s_doc in snippet_docs:
        artists = s_doc.get("ArtistsList") or []
        snips = (s_doc.get("Concept_Snippets") or {}).get(word) or []
        if isinstance(snips, str):
            snips = [snips]
        for art in artists:
            if art and snips:
                if art not in artist_snippets_dict:
                    artist_snippets_dict[art] = []
                for snip in snips:
                    if snip not in artist_snippets_dict[art] and len(artist_snippets_dict[art]) < 5:
                        artist_snippets_dict[art].append(str(snip).strip())

    artist_snippets = [
        SnippetsByArtist(artist=art, snippets=snips)
        for art, snips in artist_snippets_dict.items()
    ]

    # 6. ConceptSnippets
    concept_snippets = []
    for s_doc in snippet_docs:
        cs = (s_doc.get("Concept_Snippets") or {}).get(word) or []
        if isinstance(cs, str):
            cs = [cs]
        yr_val = s_doc.get("Year")
        if yr_val is not None:
            try:
                yr_val = int(yr_val)
            except Exception:
                yr_val = None

        era_val = None
        if yr_val:
            if yr_val < 1850:
                era_val = "1785–1849"
            elif yr_val < 1900:
                era_val = "1850–1899"
            elif yr_val < 1950:
                era_val = "1900–1949"
            elif yr_val < 1980:
                era_val = "1950–1979"
            else:
                era_val = "1980–2019"

        pub_str = str(s_doc.get("Publication")) if s_doc.get("Publication") else None
        date_str = str(s_doc.get("DateStr") or s_doc.get("Date") or "") if (s_doc.get("DateStr") or s_doc.get("Date")) else None
        title_str = str(s_doc.get("Title")) if s_doc.get("Title") else None
        author_str = str(s_doc.get("Author")) if s_doc.get("Author") else None

        for snip_text in cs:
            if snip_text and str(snip_text).strip():
                concept_snippets.append(
                    ContextSnippet(
                        snippet=str(snip_text).strip(),
                        publication=pub_str,
                        date=date_str,
                        year=yr_val,
                        title=title_str,
                        author=author_str,
                        era=era_val
                    )
                )

    return WordCount(
        _id=f"{word}_{clean_cat or 'all'}_{clean_art or 'all'}",
        Word=word,
        WordConcept=[],
        TotalCount=total_count,
        YearCounts=year_counts,
        CategoryCounts=category_counts,
        ArtistCounts=artist_counts,
        ArtistSnippets=artist_snippets,
        ConceptCounts=[],
        SentimentCounts=sentiment_counts,
        ConceptSnippets=concept_snippets
    )


@strawberry.type
class Query:
    @strawberry.field
    async def criticism(self, info: Info, id: str) -> Optional[Criticism]:
        # Project only text fields if caller only requested fullText/extractedText (e.g. Read Full Text expand)
        projection = None
        try:
            if getattr(info, "selected_fields", None):
                selected = {
                    getattr(f, "name", "")
                    for rf in info.selected_fields
                    for f in getattr(rf, "selections", []) or []
                }
                if selected and selected <= {"id", "fullText", "text", "extractedText"}:
                    projection = {
                        "_id": 1,
                        "Id": 1,
                        "Full_text": 1,
                        "full_text": 1,
                        "text": 1,
                        "extracted_text": 1,
                        "Extracted_text": 1,
                    }
        except Exception:
            projection = None

        # Sequential indexed _id lookup avoids $or COLLSCAN on unindexed "Id" field
        doc = await criticism_collection.find_one({"_id": id}, projection)
        if doc is None and ObjectId.is_valid(id):
            doc = await criticism_collection.find_one({"_id": ObjectId(id)}, projection)
        if doc is None:
            doc = await criticism_collection.find_one({"Id": id}, projection)

        if doc:
            return map_to_criticism(doc)
        return None

    @strawberry.field
    async def filter_metadata(self) -> FilterMetadata:
        try:
            total = await criticism_collection.estimated_document_count()
            corpus_totals = await get_corpus_totals()
            years = [int(y) for y in corpus_totals.get("years", {}).keys() if str(y).isdigit() and 1700 <= int(y) <= 2050]
            min_yr = min(years) if years else 1785
            max_yr = max(years) if years else 2019
            return FilterMetadata(
                categories=PRIMARY_CATEGORIES,
                sentiments=PRIMARY_SENTIMENTS,
                total_criticisms=total,
                min_year=min_yr,
                max_year=max_yr
            )
        except Exception as e:
            print(f"Error fetching filter metadata: {e}")
            return FilterMetadata(categories=[], sentiments=[], total_criticisms=0, min_year=1785, max_year=2019)

    @strawberry.field
    async def available_concepts(self) -> List[ConceptItem]:
        try:
            cursor = word_collection.find({}, {"Word": 1, "TotalCount": 1}).sort("Word", 1)
            docs = await cursor.to_list(length=1000)
            return [
                ConceptItem(
                    word=str(d.get("Word") or d.get("_id") or ""),
                    total_count=int(d.get("TotalCount") or 0)
                )
                for d in docs if (d.get("Word") or d.get("_id"))
            ]
        except Exception as e:
            print(f"Error fetching available concepts: {e}")
            return []

    @strawberry.field
    async def search_criticisms(
        self,
        info: Info,
        query: Optional[str] = None,
        artist: Optional[str] = None,
        author: Optional[str] = None,
        category: Optional[str] = None,
        sentiment: Optional[str] = None,
        concept: Optional[str] = None,
        start_year: Optional[int] = None,
        end_year: Optional[int] = None,
        sort_by: Optional[str] = "date_desc",
        page: int = 1,
        page_size: int = 20
    ) -> CriticismSearchResult:
        page = max(1, page)
        page_size = max(1, min(100, page_size))
        non_text_clauses = []

        epoch_clause = build_year_epoch_filter(start_year, end_year)
        if epoch_clause:
            non_text_clauses.append(epoch_clause)

        solo_cat = None
        if category and category.strip() and category.strip().lower() != "all":
            clean_cat = category.strip()
            if clean_cat in PRIMARY_CATEGORIES:
                non_text_clauses.append({"PrimaryCategory": clean_cat})
                solo_cat = clean_cat
            else:
                cat_regex = map_category_to_regex(clean_cat)
                non_text_clauses.append({"Category": {"$regex": cat_regex, "$options": "i"}})

        solo_sent = None
        if sentiment and sentiment.strip() and sentiment.strip().lower() != "all":
            clean_sent = sentiment.strip()
            if clean_sent in PRIMARY_SENTIMENTS:
                non_text_clauses.append({"PrimarySentiment": clean_sent})
                solo_sent = clean_sent
            else:
                sent_regex = map_sentiment_to_regex(clean_sent)
                non_text_clauses.append({"Sentiment": {"$regex": sent_regex, "$options": "i"}})

        if author and author.strip():
            non_text_clauses.append({"Author": {"$regex": f"^{re.escape(author.strip())}", "$options": "i"}})

        if artist and artist.strip():
            art_clause = await resolve_artist_filter(artist)
            if art_clause.get("_id") == "__NO_ARTIST_MATCH__":
                return CriticismSearchResult(
                    items=[],
                    total=0,
                    page=page,
                    page_size=page_size,
                    total_pages=1,
                )
            if art_clause:
                non_text_clauses.append(art_clause)

        if concept and concept.strip():
            non_text_clauses.append({"Found_Concepts": concept.strip().lower()})

        has_text_query = bool(query and query.strip())
        q_clean = query.strip() if has_text_query else ""

        filter_clauses = list(non_text_clauses)
        if has_text_query:
            filter_clauses.append({"$text": {"$search": q_clean}})

        mongo_filter = {"$and": filter_clauses} if filter_clauses else {}
        skip = (page - 1) * page_size

        # Determine sort criteria
        sort_mode = (sort_by or "date_desc").strip().lower()
        if sort_mode == "date_asc":
            sort_criteria = [("DateEpoch", 1), ("_id", 1)]
        elif sort_mode == "title_asc":
            sort_criteria = [("Title", 1), ("DateEpoch", -1)]
        elif sort_mode == "title_desc":
            sort_criteria = [("Title", -1), ("DateEpoch", -1)]
        elif sort_mode == "author_asc":
            sort_criteria = [("Author", 1), ("DateEpoch", -1)]
        elif sort_mode == "author_desc":
            sort_criteria = [("Author", -1), ("DateEpoch", -1)]
        else:  # date_desc default
            sort_criteria = [("DateEpoch", -1), ("_id", -1)]

        include_full_text = wants_full_text_fields(info)
        doc_projection = None if include_full_text else {"Full_text": 0, "extracted_text": 0}

        async def fetch_by_ids(page_ids):
            if not page_ids:
                return []
            full_docs_cursor = criticism_collection.find({"_id": {"$in": page_ids}}, doc_projection)
            docs_by_id = {d["_id"]: d async for d in full_docs_cursor}
            return [docs_by_id[pid] for pid in page_ids if pid in docs_by_id]

        async def fast_broad_text_ids():
            patterns = compile_text_patterns(q_clean)
            if not patterns:
                return None
            non_text_filter = {"$and": non_text_clauses} if non_text_clauses else {}
            needed = skip + page_size
            matched_ids = []
            scanned = 0
            cursor = (
                criticism_collection.find(
                    non_text_filter,
                    {"_id": 1, "Title": 1, "Summary": 1, "Author": 1, "Full_text": 1},
                )
                .sort(sort_criteria)
                .batch_size(100)
            )
            try:
                async for doc in cursor:
                    scanned += 1
                    haystack = (
                        f"{doc.get('Title') or ''}\n"
                        f"{doc.get('Summary') or ''}\n"
                        f"{doc.get('Author') or ''}\n"
                        f"{doc.get('Full_text') or ''}"
                    )
                    if all(p.search(haystack) for p in patterns):
                        matched_ids.append(doc["_id"])
                        if len(matched_ids) >= needed:
                            return matched_ids[skip:needed]
                    if scanned >= 1500:
                        return None
            finally:
                await cursor.close()
            return matched_ids[skip:needed]

        # Fast parallel / cached execution
        try:
            if has_text_query:
                total = await criticism_collection.count_documents(mongo_filter, limit=2000)
                if total == 0:
                    raw_docs = []
                elif total >= 2000 and sort_mode in ("date_desc", "date_asc") and skip < 500:
                    page_ids = await fast_broad_text_ids()
                    if page_ids is None:
                        id_docs = await (
                            criticism_collection.find(mongo_filter, {"_id": 1})
                            .sort(sort_criteria)
                            .skip(skip)
                            .limit(page_size)
                            .to_list(length=page_size)
                        )
                        page_ids = [d["_id"] for d in id_docs]
                    raw_docs = await fetch_by_ids(page_ids)
                else:
                    id_docs = await (
                        criticism_collection.find(mongo_filter, {"_id": 1})
                        .sort(sort_criteria)
                        .skip(skip)
                        .limit(page_size)
                        .to_list(length=page_size)
                    )
                    raw_docs = await fetch_by_ids([d["_id"] for d in id_docs])
            else:
                # Use O(1) corpus_totals cache for single-category or single-sentiment queries
                cached_total = None
                if len(non_text_clauses) == 1:
                    corpus_totals = await get_corpus_totals()
                    if solo_cat and solo_cat in corpus_totals.get("categories", {}):
                        cached_total = int(corpus_totals["categories"][solo_cat])
                    elif solo_sent and solo_sent in corpus_totals.get("sentiments", {}):
                        cached_total = int(corpus_totals["sentiments"][solo_sent])

                find_task = (
                    criticism_collection.find(mongo_filter, doc_projection)
                    .sort(sort_criteria)
                    .skip(skip)
                    .limit(page_size)
                    .to_list(length=page_size)
                )

                if not mongo_filter:
                    count_task = criticism_collection.estimated_document_count()
                    total, raw_docs = await asyncio.gather(count_task, find_task)
                elif cached_total is not None:
                    total = cached_total
                    raw_docs = await find_task
                else:
                    count_task = criticism_collection.count_documents(mongo_filter)
                    total, raw_docs = await asyncio.gather(count_task, find_task)
        except Exception as e:
            err_str = str(e).lower()
            if "text index required" in err_str or "indexnotfound" in err_str:
                import logging
                logging.getLogger("aesthetic.graphql").warning(
                    f"Text index missing during search_criticisms ({e}). Triggering index build and falling back to regex."
                )
                from .database import ensure_indexes
                asyncio.create_task(ensure_indexes())

                # Rebuild filter replacing $text with title/summary regex
                fallback_filters = list(non_text_clauses)
                if has_text_query:
                    q_regex = re.escape(q_clean)
                    fallback_filters.append({
                        "$or": [
                            {"Title": {"$regex": q_regex, "$options": "i"}},
                            {"Summary": {"$regex": q_regex, "$options": "i"}}
                        ]
                    })
                mongo_filter = {"$and": fallback_filters} if fallback_filters else {}
                count_task = criticism_collection.count_documents(mongo_filter, limit=2000)
                find_task = (
                    criticism_collection.find(mongo_filter, doc_projection)
                    .sort(sort_criteria)
                    .skip(skip)
                    .limit(page_size)
                    .to_list(length=page_size)
                )
                total, raw_docs = await asyncio.gather(count_task, find_task)
            else:
                raise e

        total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 1

        items = [map_to_criticism(d) for d in raw_docs]
        return CriticismSearchResult(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=total_pages
        )

    @strawberry.field
    async def criticisms(self) -> List[Criticism]:
        criticisms_list = await criticism_collection.find().limit(100).to_list(length=100)
        return [map_to_criticism(c) for c in criticisms_list]

    @strawberry.field
    async def total_count(self) -> int:
        return await criticism_collection.estimated_document_count()

    @strawberry.field
    async def word_counts(
        self,
        words: List[str],
        category: Optional[str] = None,
        artist: Optional[str] = None
    ) -> List[WordCount]:
        cleaned_words = [w.strip().lower() for w in words if w and w.strip()]
        if not cleaned_words:
            return []

        clean_cat = category.strip() if category and category.strip() and category.strip().lower() != "all" else None
        clean_art = artist.strip() if artist and artist.strip() else None

        if clean_cat or clean_art:
            corpus_totals = await get_corpus_totals()
            cat_year_totals = await get_category_year_totals() if clean_cat else {}
            tasks = [
                aggregate_filtered_word_count(w, clean_cat, clean_art, corpus_totals, cat_year_totals)
                for w in cleaned_words
            ]
            return await asyncio.gather(*tasks)

        cursor = word_collection.find({"Word": {"$in": cleaned_words}})
        results = await cursor.to_list(length=None)
        if not results:
            return []

        corpus_totals = await get_corpus_totals()
        c_years = corpus_totals.get("years", {})
        c_cats = corpus_totals.get("categories", {})
        c_sents = corpus_totals.get("sentiments", {})

        word_count_list = []
        for result in results:
            total_count = int(result.get("TotalCount", 0))

            raw_year_counts = result.get("YearCounts") or {}
            norm_year_counts = result.get("YearCountsNormalized") or {}
            year_counts = []
            for yr_key, count_val in raw_year_counts.items():
                yr_int = int(yr_key) if str(yr_key).isdigit() else 0
                c_val = float(count_val)
                tot_yr = c_years.get(yr_int) or c_years.get(str(yr_key)) or 0
                if str(yr_key) in norm_year_counts:
                    norm_c = float(norm_year_counts[str(yr_key)])
                elif tot_yr > 0:
                    norm_c = round((c_val / tot_yr) * 100, 3)
                else:
                    norm_c = 0.0

                year_counts.append(CountByYear(
                    year=yr_int,
                    count=c_val,
                    normalized_count=norm_c,
                    total_records=tot_yr if tot_yr > 0 else None
                ))

            # Categories (both % share of word and normalized per 100 records)
            raw_cat_counts_db = result.get("CategoryCountsRaw") or {}
            norm_cat_counts_db = result.get("CategoryCountsNormalized") or {}
            raw_category_counts = result.get("CategoryCounts") or {}
            canonical_category_counts = {cat: 0.0 for cat in PRIMARY_CATEGORIES}
            for cat, count in raw_category_counts.items():
                canonical_cat = map_to_primary_category(cat)
                canonical_category_counts[canonical_cat] = canonical_category_counts.get(canonical_cat, 0.0) + float(count)

            category_counts = []
            for cat in PRIMARY_CATEGORIES:
                pct_val = round(canonical_category_counts[cat], 2)
                tot_cat = c_cats.get(cat, 0)

                if cat in raw_cat_counts_db:
                    c_raw = float(raw_cat_counts_db[cat])
                else:
                    c_raw = round((pct_val / 100.0) * total_count, 1)

                if cat in norm_cat_counts_db:
                    c_norm = float(norm_cat_counts_db[cat])
                elif tot_cat > 0:
                    c_norm = round((c_raw / tot_cat) * 100, 3)
                else:
                    c_norm = 0.0

                category_counts.append(CountByCategory(
                    category=cat,
                    count=pct_val,
                    raw_count=c_raw,
                    normalized_count=c_norm,
                    total_records=tot_cat if tot_cat > 0 else None
                ))

            # Sentiments (both % share of word and normalized per 100 records)
            raw_sent_counts_db = result.get("SentimentCountsRaw") or {}
            norm_sent_counts_db = result.get("SentimentCountsNormalized") or {}
            raw_sentiment_counts = result.get("SentimentCounts") or {}
            canonical_sentiment_counts = {sent: 0.0 for sent in PRIMARY_SENTIMENTS}
            for sent, count in raw_sentiment_counts.items():
                s_lower = str(sent).strip().lower()
                if ("pos" in s_lower and "neg" in s_lower) or "mix" in s_lower:
                    canonical_sentiment_counts["Mixed"] += float(count)
                elif "pos" in s_lower:
                    canonical_sentiment_counts["Positive"] += float(count)
                elif "neg" in s_lower:
                    canonical_sentiment_counts["Negative"] += float(count)
                else:
                    canonical_sentiment_counts["Neutral"] += float(count)

            sentiment_counts = []
            for sent in PRIMARY_SENTIMENTS:
                pct_val = round(canonical_sentiment_counts[sent], 2)
                tot_sent = c_sents.get(sent, 0)

                if sent in raw_sent_counts_db:
                    s_raw = float(raw_sent_counts_db[sent])
                else:
                    s_raw = round((pct_val / 100.0) * total_count, 1)

                if sent in norm_sent_counts_db:
                    s_norm = float(norm_sent_counts_db[sent])
                elif tot_sent > 0:
                    s_norm = round((s_raw / tot_sent) * 100, 3)
                else:
                    s_norm = 0.0

                sentiment_counts.append(CountBySentiment(
                    sentiment=sent,
                    count=pct_val,
                    raw_count=s_raw,
                    normalized_count=s_norm,
                    total_records=tot_sent if tot_sent > 0 else None
                ))


            artist_counts = [
                CountByArtist(
                    artist=str(art),
                    count=float(count),
                    percentage=round((float(count) / total_count) * 100, 2) if total_count > 0 else 0.0
                )
                for art, count in (result.get("ArtistCounts") or {}).items()
            ]
            artist_snippets = [
                SnippetsByArtist(artist=str(art), snippets=snippets if isinstance(snippets, list) else [str(snippets)])
                for art, snippets in (result.get("ArtistSnippets") or {}).items()
            ]
            concept_counts = [
                CountByConcept(concept=str(c), count=float(count))
                for c, count in (result.get("ConceptCounts") or {}).items()
            ]

            raw_word_concept = result.get("WordConcept")
            word_concept_list = (
                raw_word_concept if isinstance(raw_word_concept, list) 
                else [str(raw_word_concept)] if raw_word_concept else []
            )

            raw_concept_snippets = result.get("ConceptSnippets") or []
            concept_snippets = []
            for item in raw_concept_snippets:
                if isinstance(item, dict):
                    yr_val = int(item["year"]) if item.get("year") is not None else None
                    era_val = str(item.get("era")) if item.get("era") else None
                    if not era_val and yr_val:
                        if yr_val < 1850:
                            era_val = "1785–1849"
                        elif yr_val < 1900:
                            era_val = "1850–1899"
                        elif yr_val < 1950:
                            era_val = "1900–1949"
                        elif yr_val < 1980:
                            era_val = "1950–1979"
                        else:
                            era_val = "1980–2019"

                    concept_snippets.append(
                        ContextSnippet(
                            snippet=str(item.get("snippet") or item.get("text") or ""),
                            publication=str(item.get("publication")) if item.get("publication") else None,
                            date=str(item.get("date")) if item.get("date") else None,
                            year=yr_val,
                            title=str(item.get("title")) if item.get("title") else None,
                            author=str(item.get("author")) if item.get("author") else None,
                            era=era_val,
                        )
                    )
                elif isinstance(item, str) and item.strip():
                    concept_snippets.append(ContextSnippet(snippet=item.strip()))

            word_count_list.append(WordCount(
                _id=str(result.get("_id") or result.get("Word", "")),
                Word=result.get("Word", ""),
                WordConcept=word_concept_list,
                TotalCount=total_count,
                YearCounts=year_counts,
                CategoryCounts=category_counts,
                ArtistCounts=artist_counts,
                ArtistSnippets=artist_snippets,
                ConceptCounts=concept_counts,
                SentimentCounts=sentiment_counts,
                ConceptSnippets=concept_snippets
            ))
        return word_count_list
