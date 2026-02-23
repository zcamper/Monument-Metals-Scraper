import asyncio
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote_plus, urlparse

from apify import Actor
from bs4 import BeautifulSoup
from curl_cffi.requests import Session

SITE_HOST = 'monumentmetals.com'
SITE_HOSTS = {'monumentmetals.com', 'www.monumentmetals.com'}
BASE_URL = 'https://monumentmetals.com'
GRAPHQL_URL = 'https://monumentmetals.com/graphql'
SEARCH_URL_TEMPLATE = 'https://monumentmetals.com/catalogsearch/result/?q={query}'
AVAILABILITY_STATES = ['In Stock', 'Out of Stock', 'Pre-Order', 'Sold Out', 'Coming Soon', 'Discontinued']
MAX_DESCRIPTION_LENGTH = 2000
SKIP_PATH_SEGMENTS = ['/about/', '/contact/', '/faq/', '/help/', '/blog/', '/customer/', '/checkout/', '/cart/', '/shipping/', '/privacy/', '/terms/']

products_scraped = 0
scraped_urls: set[str] = set()

# GraphQL query for product search
SEARCH_QUERY = '''
query ProductSearch($search: String!, $pageSize: Int!, $currentPage: Int!) {
  products(search: $search, pageSize: $pageSize, currentPage: $currentPage) {
    total_count
    items {
      name
      sku
      url_key
      url_suffix
      stock_status
      image {
        url
      }
      small_image {
        url
        label
      }
      price_range {
        minimum_price {
          final_price {
            value
            currency
          }
          regular_price {
            value
            currency
          }
        }
      }
      short_description {
        html
      }
      description {
        html
      }
    }
  }
}
'''

# GraphQL query for category products by URL key
CATEGORY_QUERY = '''
query CategoryProducts($urlKey: String!, $pageSize: Int!, $currentPage: Int!) {
  categoryList(filters: { url_key: { eq: $urlKey } }) {
    id
    name
    product_count
    products(pageSize: $pageSize, currentPage: $currentPage) {
      total_count
      items {
        name
        sku
        url_key
        url_suffix
        stock_status
        image {
          url
        }
        small_image {
          url
          label
        }
        price_range {
          minimum_price {
            final_price {
              value
              currency
            }
            regular_price {
              value
              currency
            }
          }
        }
        short_description {
          html
        }
        description {
          html
        }
      }
    }
  }
}
'''

# GraphQL query for single product by URL key
PRODUCT_QUERY = '''
query ProductDetail($urlKey: String!) {
  products(filter: { url_key: { eq: $urlKey } }, pageSize: 1) {
    items {
      name
      sku
      url_key
      url_suffix
      stock_status
      image {
        url
      }
      price_range {
        minimum_price {
          final_price {
            value
            currency
          }
          regular_price {
            value
            currency
          }
        }
      }
      short_description {
        html
      }
      description {
        html
      }
    }
  }
}
'''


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
    if path.endswith('.html') and not is_category_url(url):
        return True
    return False


def url_key_from_url(url: str) -> str:
    """Extract the URL key from a Monument Metals URL."""
    parsed = urlparse(url)
    path = parsed.path.strip('/')
    if path.endswith('.html'):
        path = path[:-5]
    # Remove category prefixes (e.g., silver/product-slug -> product-slug)
    segments = path.split('/')
    return segments[-1] if segments else path


def graphql_request(http: Session, query: str, variables: dict, proxies: dict) -> dict | None:
    """Execute a GraphQL request against the Monument Metals API."""
    payload = json.dumps({'query': query, 'variables': variables})
    headers = {
        'Content-Type': 'application/json',
        'Store': 'default',
    }
    try:
        resp = http.post(GRAPHQL_URL, data=payload, headers=headers, proxies=proxies, timeout=30)
        if resp.status_code != 200:
            Actor.log.warning(f"GraphQL returned {resp.status_code}")
            return None
        data = resp.json()
        if 'errors' in data:
            Actor.log.warning(f"GraphQL errors: {data['errors']}")
        return data.get('data')
    except Exception as e:
        Actor.log.error(f"GraphQL request failed: {e}")
        return None


def parse_graphql_item(item: dict) -> dict:
    """Parse a GraphQL product item into our standard format."""
    name = item.get('name', '')
    sku = item.get('sku', '')
    url_key = item.get('url_key', '')
    url_suffix = item.get('url_suffix', '.html')
    url = f"{BASE_URL}/{url_key}{url_suffix}" if url_key else ''

    # Price
    price_numeric = None
    price_text = None
    price_range = item.get('price_range', {})
    min_price = price_range.get('minimum_price', {})
    final = min_price.get('final_price', {})
    if final and final.get('value') is not None:
        price_numeric = float(final['value'])
        price_text = f"${price_numeric:,.2f}"

    # Image
    image_url = None
    image = item.get('image', {})
    if image and image.get('url'):
        image_url = image['url']
    if not image_url:
        small = item.get('small_image', {})
        if small and small.get('url'):
            image_url = small['url']

    # Availability
    stock_status = item.get('stock_status', '')
    if stock_status == 'IN_STOCK':
        availability = 'In Stock'
    elif stock_status == 'OUT_OF_STOCK':
        availability = 'Out of Stock'
    else:
        availability = 'Unknown'

    # Description — prefer full description, fall back to short
    description = None
    desc = item.get('description', {})
    if desc and desc.get('html'):
        description = BeautifulSoup(desc['html'], 'html.parser').get_text(strip=True)
    if not description:
        short = item.get('short_description', {})
        if short and short.get('html'):
            description = BeautifulSoup(short['html'], 'html.parser').get_text(strip=True)
    if description:
        description = description[:MAX_DESCRIPTION_LENGTH]

    return {
        'url': url,
        'name': name,
        'price': price_text,
        'priceNumeric': price_numeric,
        'imageUrl': image_url,
        'sku': sku or None,
        'availability': availability,
        'description': description,
    }


def init_session(proxies: dict) -> Session:
    http = Session(impersonate="chrome110")
    home_resp = http.get(f"{BASE_URL}/", proxies=proxies, timeout=30)
    Actor.log.info(f"Homepage warm-up: status={home_resp.status_code}, cookies={len(http.cookies)}")
    if home_resp.status_code != 200:
        Actor.log.warning(f"Homepage returned {home_resp.status_code}, scraping may fail")
    http.headers.update({'Referer': f'{BASE_URL}/'})
    return http


async def scrape_search(http: Session, query: str, proxies: dict, max_items: int) -> None:
    """Scrape search results using the GraphQL API."""
    global products_scraped
    page = 1
    page_size = min(40, max_items - products_scraped)

    while products_scraped < max_items:
        Actor.log.info(f"GraphQL search: query='{query}', page={page}, pageSize={page_size}")
        data = graphql_request(http, SEARCH_QUERY, {
            'search': query,
            'pageSize': page_size,
            'currentPage': page,
        }, proxies)

        if not data or 'products' not in data:
            Actor.log.warning("No products data in GraphQL response")
            break

        products = data['products']
        total = products.get('total_count', 0)
        items = products.get('items', [])
        Actor.log.info(f"GraphQL search: {total} total results, got {len(items)} on page {page}")

        if not items:
            break

        for item in items:
            if products_scraped >= max_items:
                break

            parsed = parse_graphql_item(item)
            prod_url = parsed['url'].rstrip('/')
            if not prod_url or prod_url in scraped_urls:
                continue
            scraped_urls.add(prod_url)

            await Actor.push_data({
                **parsed,
                'url': prod_url,
                'scrapedAt': datetime.now(timezone.utc).isoformat(),
            })

            products_scraped += 1
            Actor.log.info(f"Scraped {products_scraped}/{max_items} products")

        if len(items) < page_size:
            break
        page += 1
        page_size = min(40, max_items - products_scraped)


async def scrape_category(http: Session, url: str, proxies: dict, max_items: int) -> None:
    """Scrape category products using the GraphQL API."""
    global products_scraped
    url_key = url_key_from_url(url)
    page = 1
    page_size = min(40, max_items - products_scraped)

    Actor.log.info(f"Scraping category via GraphQL: url_key='{url_key}'")

    while products_scraped < max_items:
        data = graphql_request(http, CATEGORY_QUERY, {
            'urlKey': url_key,
            'pageSize': page_size,
            'currentPage': page,
        }, proxies)

        if not data or not data.get('categoryList'):
            Actor.log.warning(f"No category found for url_key='{url_key}', trying as search")
            await scrape_search(http, url_key.replace('-', ' '), proxies, max_items)
            return

        category = data['categoryList'][0]
        products = category.get('products', {})
        total = products.get('total_count', 0)
        items = products.get('items', [])
        Actor.log.info(f"Category '{category.get('name', url_key)}': {total} total, got {len(items)} on page {page}")

        if not items:
            break

        for item in items:
            if products_scraped >= max_items:
                break

            parsed = parse_graphql_item(item)
            prod_url = parsed['url'].rstrip('/')
            if not prod_url or prod_url in scraped_urls:
                continue
            scraped_urls.add(prod_url)

            await Actor.push_data({
                **parsed,
                'url': prod_url,
                'scrapedAt': datetime.now(timezone.utc).isoformat(),
            })

            products_scraped += 1
            Actor.log.info(f"Scraped {products_scraped}/{max_items} products")

        if len(items) < page_size:
            break
        page += 1
        page_size = min(40, max_items - products_scraped)


async def scrape_product(http: Session, url: str, proxies: dict, max_items: int) -> None:
    """Scrape a single product using the GraphQL API."""
    global products_scraped
    if products_scraped >= max_items:
        return

    url = url.rstrip('/')
    if url in scraped_urls:
        return
    scraped_urls.add(url)

    url_key = url_key_from_url(url)
    Actor.log.info(f"Fetching product via GraphQL ({products_scraped + 1}/{max_items}): url_key='{url_key}'")

    data = graphql_request(http, PRODUCT_QUERY, {'urlKey': url_key}, proxies)
    if not data or not data.get('products', {}).get('items'):
        Actor.log.warning(f"Product not found via GraphQL: url_key='{url_key}'")
        return

    item = data['products']['items'][0]
    parsed = parse_graphql_item(item)

    await Actor.push_data({
        **parsed,
        'url': url,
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

        search_queries = []
        start_urls = []
        for term in search_terms:
            term = term.strip()
            if term:
                search_queries.append(term)
                Actor.log.info(f"Added search term: '{term}' (will use GraphQL API)")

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

        if not search_queries and not start_urls:
            default_term = "Silver coin"
            search_queries = [default_term]
            Actor.log.info(f"No input provided, defaulting to search: '{default_term}'")

        Actor.log.info(f"Starting Monument Metals Scraper with {len(search_queries)} search queries, {len(start_urls)} start URLs, max_items={max_items}")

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

        # Process search queries via GraphQL API
        for query in search_queries:
            if products_scraped >= max_items:
                break
            await scrape_search(http, query, proxies, max_items)

        # Process start URLs
        for url in start_urls:
            if products_scraped >= max_items:
                break

            if is_search_url(url):
                # Extract query from search URL
                from urllib.parse import parse_qs
                parsed = urlparse(url)
                qs = parse_qs(parsed.query)
                query = qs.get('q', [''])[0]
                if query:
                    await scrape_search(http, query, proxies, max_items)
            elif is_category_url(url):
                await scrape_category(http, url, proxies, max_items)
            elif is_product_url(url):
                await scrape_product(http, url, proxies, max_items)
            else:
                Actor.log.warning(f"Could not classify URL, trying as search: {url}")
                url_key = url_key_from_url(url)
                await scrape_search(http, url_key.replace('-', ' '), proxies, max_items)

        Actor.log.info(f'Scraping completed. Total products scraped: {products_scraped}')


if __name__ == "__main__":
    asyncio.run(main())
