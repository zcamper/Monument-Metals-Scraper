import asyncio
import re
from datetime import datetime, timezone
from urllib.parse import quote_plus, urljoin, urlparse

from apify import Actor
from bs4 import BeautifulSoup
from curl_cffi.requests import Session

SITE_HOST = 'monumentmetals.com'
SITE_HOSTS = {'monumentmetals.com', 'www.monumentmetals.com'}
BASE_URL = 'https://monumentmetals.com'
SEARCH_URL_TEMPLATE = 'https://monumentmetals.com/catalogsearch/result/?q={query}'
AVAILABILITY_STATES = ['In Stock', 'Out of Stock', 'Pre-Order', 'Sold Out', 'Coming Soon', 'Discontinued']
MAX_DESCRIPTION_LENGTH = 2000
SKIP_PATH_SEGMENTS = ['/about/', '/contact/', '/faq/', '/help/', '/blog/', '/customer/', '/checkout/', '/cart/', '/shipping/', '/privacy/', '/terms/']

products_scraped = 0
scraped_urls: set[str] = set()


def parse_price(price_str: str) -> float | None:
    if not price_str:
        return None
    match = re.search(r'\$?([\d,]+\.?\d*)', price_str)
    if match:
        try:
            return float(match.group(1).replace(',', ''))
        except ValueError:
            return None
    return None


def validate_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ''
        return parsed.scheme in ('http', 'https') and host in SITE_HOSTS
    except Exception:
        return False


def is_search_url(url: str) -> bool:
    return '/catalogsearch/' in url or 'q=' in url


def is_category_url(url: str) -> bool:
    if is_search_url(url):
        return False
    parsed = urlparse(url)
    path = parsed.path.lower().strip('/')
    if not path:
        return True
    # Monument Metals categories: /silver.html, /gold.html, /silver/silver-coins.html
    top_categories = ('silver', 'gold', 'platinum', 'palladium', 'copper', 'on-sale', 'new-arrivals', 'specials')
    segments = [s for s in path.replace('.html', '').split('/') if s]
    if len(segments) == 1 and segments[0] in top_categories:
        return True
    if len(segments) >= 2 and segments[0] in top_categories:
        sub = segments[1]
        if any(cat in sub for cat in ('coin', 'bar', 'round', 'bullion', 'mint', 'eagle', 'maple', 'all-')):
            return True
    if 'inventory' in path:
        return True
    return False


def is_product_url(url: str) -> bool:
    if not validate_url(url):
        return False
    if is_search_url(url):
        return False
    if any(skip in url for skip in SKIP_PATH_SEGMENTS):
        return False
    parsed = urlparse(url)
    path = parsed.path.strip('/')
    if not path:
        return False
    # Monument Metals products end in .html and are NOT categories
    if path.endswith('.html') and not is_category_url(url):
        return True
    return False


def extract_listing_products(html: str, base_url: str) -> list[dict]:
    """Extract products from a Magento 2 listing page HTML."""
    soup = BeautifulSoup(html, 'html.parser')
    products = []
    seen = set()

    # Strategy 1: Magento 2 product-item selectors
    for item in soup.select('.product-item, .product-item-info'):
        link_el = (
            item.select_one('a.product-item-link')
            or item.select_one('a.product-item-photo')
            or item.select_one('a[href]')
        )
        if not link_el:
            continue

        url = urljoin(base_url, link_el.get('href', ''))
        if url in seen or not validate_url(url):
            continue
        seen.add(url)

        name_el = item.select_one('.product-item-link, .product-item-name a, h2 a, h3 a')
        name = name_el.get_text(strip=True) if name_el else (link_el.get('title', '') or link_el.get_text(strip=True))

        price_el = item.select_one('.price-box .price, [data-price-type="finalPrice"] .price, .price-wrapper .price, .price')
        price = price_el.get_text(strip=True) if price_el else None

        img_el = item.select_one('img.product-image-photo, img[src]')
        image = None
        if img_el:
            image = img_el.get('src') or img_el.get('data-src')

        if name:
            products.append({'url': url, 'name': name, 'price': price, 'image': image})

    # Strategy 2: Broader product grid fallback
    if not products:
        for item in soup.select('.products-grid li, .products.list .item, ol.product-items > li'):
            link_el = item.select_one('a[href]')
            if not link_el:
                continue
            url = urljoin(base_url, link_el.get('href', ''))
            if url in seen or not validate_url(url):
                continue
            seen.add(url)

            name = link_el.get_text(strip=True) or link_el.get('title', '')
            price_el = item.select_one('[class*="price"]')
            price = price_el.get_text(strip=True) if price_el else None
            img_el = item.select_one('img[src]')
            image = img_el.get('src') if img_el else None

            if name and len(name) > 3:
                products.append({'url': url, 'name': name, 'price': price, 'image': image})

    return products


def extract_product_details(html: str) -> dict:
    """Extract product details from a Magento 2 product page HTML."""
    soup = BeautifulSoup(html, 'html.parser')

    # Name
    h1 = soup.select_one('h1.page-title, h1')
    name = h1.get_text(strip=True) if h1 else None

    # Price
    price_el = soup.select_one(
        '.price-box .price, .product-info-price .price, '
        '[data-price-type="finalPrice"] .price, .special-price .price, '
        '.normal-price .price, span.price'
    )
    price_text = price_el.get_text(strip=True) if price_el else None

    # Image — og:image first, then product gallery
    og_image = soup.select_one('meta[property="og:image"]')
    image_url = og_image.get('content') if og_image else None
    if not image_url:
        img_el = soup.select_one('.gallery-placeholder img, .fotorama__stage img, .product-image-photo')
        image_url = img_el.get('src') if img_el else None

    # SKU
    sku_el = soup.select_one('[itemprop="sku"], .product.attribute.sku .value, .sku .value')
    sku = sku_el.get_text(strip=True) if sku_el else None
    if not sku:
        meta_sku = soup.select_one('meta[itemprop="sku"]')
        sku = meta_sku.get('content') if meta_sku else None

    # Availability
    availability = "Unknown"
    avail_el = soup.select_one('[itemprop="availability"]')
    if avail_el:
        avail_text = avail_el.get('content', '') or avail_el.get('href', '') or avail_el.get_text()
        if 'InStock' in avail_text or 'instock' in avail_text.lower():
            availability = "In Stock"
        elif 'OutOfStock' in avail_text or 'outofstock' in avail_text.lower():
            availability = "Out of Stock"
        elif 'PreOrder' in avail_text or 'preorder' in avail_text.lower():
            availability = "Pre-Order"

    if availability == "Unknown":
        page_text = soup.get_text()
        for state in AVAILABILITY_STATES:
            if state in page_text:
                availability = state
                break

    # Description
    desc_el = soup.select_one(
        '.product.attribute.description .value, '
        '[itemprop="description"], #description .value'
    )
    description = desc_el.get_text(strip=True)[:MAX_DESCRIPTION_LENGTH] if desc_el else None

    return {
        'name': name,
        'price': price_text if price_text and '$' in str(price_text) else None,
        'priceNumeric': parse_price(price_text) if price_text else None,
        'imageUrl': image_url,
        'sku': sku,
        'availability': availability,
        'description': description,
    }


def get_next_page_url(html: str, base_url: str) -> str | None:
    """Get the next page URL from Magento 2 pagination."""
    soup = BeautifulSoup(html, 'html.parser')
    next_link = soup.select_one('.pages a.next, a.action.next, .pages-items li.current + li a')
    if next_link:
        return urljoin(base_url, next_link.get('href', ''))
    return None


def init_session(proxies: dict) -> Session:
    http = Session(impersonate="chrome110")
    home_resp = http.get(f"{BASE_URL}/", proxies=proxies, timeout=30)
    Actor.log.info(f"Homepage warm-up: status={home_resp.status_code}, cookies={len(http.cookies)}")
    if home_resp.status_code != 200:
        Actor.log.warning(f"Homepage returned {home_resp.status_code}, scraping may fail")
    http.headers.update({'Referer': f'{BASE_URL}/'})
    return http


async def scrape_listing(http: Session, url: str, proxies: dict, max_items: int) -> None:
    global products_scraped
    page_num = 1
    current_url = url

    while current_url and products_scraped < max_items:
        Actor.log.info(f"Fetching listing page {page_num}: {current_url}")
        try:
            response = http.get(current_url, proxies=proxies, timeout=30)
        except Exception as e:
            Actor.log.error(f"Failed to fetch listing {current_url}: {e}")
            break

        if response.status_code != 200:
            Actor.log.warning(f"Non-200 status ({response.status_code}) for listing {current_url}")
            break

        products = extract_listing_products(response.text, current_url)
        Actor.log.info(f"Found {len(products)} products on listing page {page_num}")

        skipped = 0
        for product in products:
            if products_scraped >= max_items:
                break

            prod_url = product['url'].rstrip('/')
            if not is_product_url(prod_url):
                skipped += 1
                continue
            if prod_url in scraped_urls:
                continue
            scraped_urls.add(prod_url)

            try:
                prod_resp = http.get(prod_url, proxies=proxies, timeout=30)
                if prod_resp.status_code == 200:
                    details = extract_product_details(prod_resp.text)
                    await Actor.push_data({
                        'url': prod_url,
                        'name': details['name'] or product.get('name', ''),
                        'price': details['price'] or (product.get('price') if product.get('price') and '$' in str(product.get('price')) else None),
                        'priceNumeric': details['priceNumeric'] or parse_price(product.get('price')),
                        'imageUrl': details['imageUrl'] or product.get('image'),
                        'sku': details['sku'],
                        'availability': details['availability'],
                        'description': details['description'],
                        'scrapedAt': datetime.now(timezone.utc).isoformat(),
                    })
                else:
                    Actor.log.warning(f"Product page {prod_url} returned {prod_resp.status_code}, using listing data")
                    price_text = product.get('price')
                    await Actor.push_data({
                        'url': prod_url,
                        'name': product.get('name', ''),
                        'price': price_text if price_text and '$' in str(price_text) else None,
                        'priceNumeric': parse_price(price_text) if price_text else None,
                        'imageUrl': product.get('image'),
                        'sku': None,
                        'availability': 'Unknown',
                        'description': None,
                        'scrapedAt': datetime.now(timezone.utc).isoformat(),
                    })
            except Exception as e:
                Actor.log.warning(f"Failed to fetch product {prod_url}: {e}")

            products_scraped += 1
            Actor.log.info(f"Scraped {products_scraped}/{max_items} products")

        if skipped:
            Actor.log.info(f"Skipped {skipped} non-product URLs")

        next_url = get_next_page_url(response.text, current_url)
        if next_url and next_url != current_url:
            current_url = next_url
            page_num += 1
        else:
            break


async def scrape_product(http: Session, url: str, proxies: dict, max_items: int) -> None:
    global products_scraped
    if products_scraped >= max_items:
        return

    url = url.rstrip('/')
    if url in scraped_urls:
        return
    scraped_urls.add(url)

    Actor.log.info(f"Fetching product ({products_scraped + 1}/{max_items}): {url}")
    try:
        response = http.get(url, proxies=proxies, timeout=30)
    except Exception as e:
        Actor.log.error(f"Failed to fetch product {url}: {e}")
        return

    if response.status_code != 200:
        Actor.log.warning(f"Non-200 status ({response.status_code}) for product {url}")
        return

    details = extract_product_details(response.text)
    await Actor.push_data({
        'url': url,
        'name': details['name'],
        'price': details['price'],
        'priceNumeric': details['priceNumeric'],
        'imageUrl': details['imageUrl'],
        'sku': details['sku'],
        'availability': details['availability'],
        'description': details['description'],
        'scrapedAt': datetime.now(timezone.utc).isoformat(),
    })

    products_scraped += 1
    Actor.log.info(f"Scraped {products_scraped}/{max_items} products")


async def main():
    global products_scraped

    async with Actor:
        actor_input = await Actor.get_input() or {}
        start_urls_input = actor_input.get("start_urls", [])
        search_terms = actor_input.get("search_terms", [])
        max_items = actor_input.get("max_items", 10)

        start_urls = []
        for term in search_terms:
            term = term.strip()
            if term:
                search_url = SEARCH_URL_TEMPLATE.format(query=quote_plus(term))
                start_urls.append(search_url)
                Actor.log.info(f"Added search term: '{term}' -> {search_url}")

        for item in start_urls_input:
            if isinstance(item, dict) and "url" in item:
                url = item["url"]
            elif isinstance(item, str):
                url = item
            else:
                continue
            if validate_url(url):
                start_urls.append(url)
            else:
                Actor.log.warning(f"Skipping non-Monument Metals URL: {url}")

        if not start_urls:
            default_term = "Silver coin"
            start_urls = [SEARCH_URL_TEMPLATE.format(query=quote_plus(default_term))]
            Actor.log.info(f"No input provided, defaulting to search: '{default_term}'")

        Actor.log.info(f"Starting Monument Metals Scraper with {len(start_urls)} start URLs, max_items={max_items}")

        Actor.log.info("Configuring RESIDENTIAL proxy with US country")
        proxy_configuration = await Actor.create_proxy_configuration(
            actor_proxy_input={
                'useApifyProxy': True,
                'apifyProxyGroups': ['RESIDENTIAL'],
                'apifyProxyCountry': 'US',
            },
        )

        proxy_url = await proxy_configuration.new_url()
        proxies = {"http": proxy_url, "https": proxy_url}

        http = init_session(proxies)

        for url in start_urls:
            if products_scraped >= max_items:
                break

            if is_search_url(url) or is_category_url(url):
                await scrape_listing(http, url, proxies, max_items)
            elif is_product_url(url):
                await scrape_product(http, url, proxies, max_items)
            else:
                Actor.log.warning(f"Could not classify URL, trying as listing: {url}")
                await scrape_listing(http, url, proxies, max_items)

        Actor.log.info(f'Scraping completed. Total products scraped: {products_scraped}')


if __name__ == "__main__":
    asyncio.run(main())
