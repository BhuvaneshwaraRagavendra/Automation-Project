# contact_page_helper/page_context_extractor.py
"""
Page Context Extractor — reads the page like a human would before touching the form.

A human opening a contact page first scans:
  - What does this company do?
  - What industry are they in?
  - What services/products do they offer?
  - What tone does the site use?

This module extracts that context in a single fast JS call so the ValueGenerator
can craft a relevant, targeted message instead of a generic one.
"""
import logging
import re
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


# ── Business type keyword patterns ────────────────────────────────────────────
# Maps a business category to (weight, keyword) tuples.
# Multi-word phrases get weight 2 (strong signal); single generic words get weight 1.
# A category must score >= 3 to win — this prevents a single incidental word
# (e.g. "property" on a staffing site) from mis-classifying the business.
#
# RULE: If a word is commonly used outside its category (e.g. "property",
# "products", "store", "training"), it MUST be a multi-word phrase or have
# weight 1 so it can't win alone.

_BUSINESS_PATTERNS: Dict[str, List[tuple]] = {
    'marketing_agency': [
        (2, 'digital marketing'), (2, 'social media marketing'), (2, 'content marketing'),
        (2, 'advertising agency'), (2, 'marketing agency'), (2, 'lead generation'),
        (2, 'email marketing'), (2, 'performance marketing'), (2, 'growth hacking'),
        (1, 'seo'), (1, 'ppc'), (1, 'branding'), (1, 'influencer'),
    ],
    'web_design': [
        (2, 'web design'), (2, 'web development'), (2, 'website design'),
        (2, 'ux design'), (2, 'ui/ux'), (2, 'mobile app'), (2, 'app development'),
        (2, 'ecommerce development'),
        (1, 'wordpress'), (1, 'shopify'), (1, 'frontend'), (1, 'backend developer'),
    ],
    'software': [
        (2, 'cloud platform'), (2, 'it solutions'), (2, 'managed services'),
        (2, 'data analytics'), (2, 'machine learning'), (2, 'artificial intelligence'),
        (2, 'automation software'),
        (1, 'software'), (1, 'saas'), (1, 'cybersecurity'),
        (1, 'erp'), (1, 'crm'),
    ],
    'legal': [
        (2, 'law firm'), (2, 'legal services'), (2, 'contract law'),
        (2, 'corporate law'), (2, 'ip law'), (2, 'real estate attorney'),
        (2, 'immigration attorney'), (2, 'personal injury'),
        (1, 'attorney'), (1, 'lawyer'), (1, 'solicitor'), (1, 'litigation'),
    ],
    'medical': [
        (2, 'medical center'), (2, 'wellness center'),
        (1, 'clinic'), (1, 'hospital'), (1, 'dental'), (1, 'dentist'),
        (1, 'doctor'), (1, 'physician'), (1, 'healthcare'),
        (1, 'physiotherapy'), (1, 'optometry'), (1, 'chiropractic'), (1, 'pharmacy'),
    ],
    'real_estate': [
        # "property" alone is too generic (appears on legal, staffing, insurance sites).
        # Only multi-word phrases are strong signals.
        (2, 'real estate'), (2, 'commercial property'), (2, 'property management'),
        (2, 'home loan'),
        (1, 'realtor'), (1, 'mortgage'), (1, 'residential'),
    ],
    'consulting': [
        (2, 'business consulting'), (2, 'management consulting'),
        (2, 'hr consulting'), (2, 'financial advisory'),
        (2, 'business coach'), (2, 'executive coaching'),
        (1, 'consulting'), (1, 'consultant'), (1, 'advisory'),
    ],
    'ecommerce': [
        # "shop", "store", "products", "buy", "order" are extremely generic.
        # Only multi-word or domain-specific phrases count as strong signals.
        (2, 'online store'), (2, 'online shop'), (2, 'free shipping'),
        (1, 'wholesale'), (1, 'supplier'), (1, 'manufacturer'), (1, 'dropship'),
        (1, 'retail'),
    ],
    'education': [
        (2, 'online course'), (2, 'e-learning'),
        (1, 'school'), (1, 'university'), (1, 'college'), (1, 'academy'),
        (1, 'certification'), (1, 'tutoring'),
    ],
    'finance': [
        (2, 'financial planning'), (2, 'wealth management'),
        (1, 'accounting'), (1, 'bookkeeping'), (1, 'tax'), (1, 'cpa'),
        (1, 'insurance'), (1, 'investment'), (1, 'fintech'),
    ],
    'construction': [
        (1, 'construction'), (1, 'contractor'), (1, 'builder'),
        (1, 'remodeling'), (1, 'renovation'), (1, 'plumbing'),
        (1, 'electrical'), (1, 'roofing'), (1, 'hvac'), (1, 'flooring'),
        (1, 'painting'), (1, 'landscaping'), (1, 'architecture'),
    ],
    'events': [
        (2, 'corporate event'), (2, 'event planning'),
        (1, 'wedding'), (1, 'venue'), (1, 'catering'),
        (1, 'photography'), (1, 'videography'), (1, 'conference'), (1, 'exhibition'),
    ],
    'recruitment': [
        (2, 'talent acquisition'), (2, 'hr agency'), (2, 'job placement'),
        (2, 'executive search'),
        (1, 'recruitment'), (1, 'staffing'), (1, 'hiring'), (1, 'headhunting'),
    ],
    'logistics': [
        (2, 'supply chain'), (2, 'last mile'),
        (1, 'logistics'), (1, 'freight'), (1, 'courier'),
        (1, 'warehousing'), (1, 'transportation'),
    ],
    'pr_communications': [
        (2, 'pr agency'), (2, 'public relations'), (2, 'media relations'),
        (2, 'press release'), (2, 'reputation management'), (2, 'crisis communications'),
        (1, 'communications'),
    ],
}


class PageContextExtractor:
    """
    Reads the page a human would before touching the form.
    Returns a structured dict with everything the ValueGenerator needs.
    """

    def extract(self, driver) -> Dict:
        """
        Single JS call extracts all page signals in one round-trip:
        title, meta description, headings, visible body text, structured data.

        Returns a context dict:
        {
            'title':          str,
            'description':    str,
            'headings':       list[str],
            'body_snippet':   str,   # first ~600 chars of visible text
            'business_type':  str,   # inferred category
            'services':       list[str],  # detected service words
            'company_name':   str,
            'full_text':      str,   # combined lowercase text for matching
        }
        """
        ctx = {
            'title': '',
            'description': '',
            'headings': [],
            'body_snippet': '',
            'business_type': 'general',
            'services': [],
            'company_name': '',
            'full_text': '',
        }

        try:
            raw = driver.execute_script("""
                var ctx = {};

                // Title
                ctx.title = document.title || '';

                // Meta description
                var metaDesc = document.querySelector(
                    'meta[name="description"], meta[property="og:description"]'
                );
                ctx.description = metaDesc ? (metaDesc.getAttribute('content') || '') : '';

                // OG site name / company name
                var ogSite = document.querySelector('meta[property="og:site_name"]');
                ctx.company_name = ogSite ? (ogSite.getAttribute('content') || '') : '';

                // Headings (h1, h2 — skip h3+ which are too granular)
                var hTags = document.querySelectorAll('h1, h2');
                ctx.headings = [];
                for (var i = 0; i < Math.min(hTags.length, 8); i++) {
                    var txt = (hTags[i].innerText || '').trim();
                    if (txt) ctx.headings.push(txt);
                }

                // Visible body text — skip nav/footer/header/script/style
                // to get the actual content text
                var bodyText = '';
                try {
                    var mainEl = document.querySelector('main, article, .content, #content, .main-content, [role="main"]');
                    if (mainEl) {
                        bodyText = (mainEl.innerText || '').trim();
                    }
                    if (!bodyText || bodyText.length < 100) {
                        bodyText = (document.body.innerText || '').trim();
                    }
                } catch(e) {
                    bodyText = (document.body.innerText || '').trim();
                }
                ctx.body_snippet = bodyText.substring(0, 700);

                // JSON-LD structured data (most reliable source for business type)
                ctx.schema_text = '';
                var scripts = document.querySelectorAll('script[type="application/ld+json"]');
                for (var s = 0; s < scripts.length; s++) {
                    ctx.schema_text += (scripts[s].textContent || '') + ' ';
                }

                return ctx;
            """)

            if raw and isinstance(raw, dict):
                ctx.update({k: v for k, v in raw.items() if v is not None})

        except Exception as e:
            logger.debug(f"PageContextExtractor JS call failed: {e}")
            # Try simple fallback
            try:
                ctx['title'] = driver.title or ''
            except Exception:
                pass

        # Combine all text for business type inference
        full_text = ' '.join(filter(None, [
            ctx.get('title', ''),
            ctx.get('description', ''),
            ' '.join(ctx.get('headings', [])),
            ctx.get('body_snippet', ''),
            ctx.get('schema_text', ''),
        ])).lower()
        ctx['full_text'] = full_text

        # Infer company name from title if not in OG
        if not ctx.get('company_name'):
            ctx['company_name'] = self._extract_company_name(ctx.get('title', ''))

        # Infer business type and services
        ctx['business_type'], ctx['services'] = self._infer_business(full_text)

        logger.debug(
            f"Page context: type={ctx['business_type']}, "
            f"company='{ctx['company_name']}', "
            f"services={ctx['services'][:3]}"
        )
        return ctx

    # ── Business type inference ───────────────────────────────────────────────

    # Minimum weighted score a category must reach to be selected.
    # Prevents a single generic word (weight 1) from winning.
    _MIN_CATEGORY_SCORE = 3

    def _infer_business(self, text: str):
        """
        Score each business category against the page text using weighted keywords.
        Multi-word phrases score 2, generic single words score 1.
        A category must reach _MIN_CATEGORY_SCORE (3) to be selected — this prevents
        a single incidental word like "property" from mis-classifying a staffing site
        as real_estate.

        Returns (best_category, list_of_matched_service_words).
        """
        scores: Dict[str, int] = {}
        matched_services: List[str] = []

        for category, weighted_keywords in _BUSINESS_PATTERNS.items():
            score = 0
            for weight, kw in weighted_keywords:
                if kw in text:
                    score += weight
                    if kw not in matched_services:
                        matched_services.append(kw)
            if score:
                scores[category] = score

        if not scores:
            return 'general', []

        best = max(scores, key=scores.get)

        # Require minimum score to avoid false classification
        if scores[best] < self._MIN_CATEGORY_SCORE:
            logger.debug(
                f"Best category '{best}' scored only {scores[best]} "
                f"(min {self._MIN_CATEGORY_SCORE}) — defaulting to 'general'"
            )
            return 'general', matched_services[:3]

        # Collect services from the winning category that appeared in text
        winning_services = [
            kw for _w, kw in _BUSINESS_PATTERNS[best] if kw in text
        ]
        return best, winning_services[:5]

    def _extract_company_name(self, title: str) -> str:
        """
        Extract company name from page title.
        Common formats: "Page Name | Company Name", "Company Name - Page Name",
        "Company Name :: Page Title"
        """
        if not title:
            return ''
        for sep in [' | ', ' - ', ' :: ', ' — ', ' – ']:
            parts = title.split(sep)
            if len(parts) >= 2:
                # Take the last part (usually the brand name)
                candidate = parts[-1].strip()
                if 2 < len(candidate) < 60:
                    return candidate
        return title.strip()[:50]
