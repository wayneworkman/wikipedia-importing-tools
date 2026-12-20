FROM php:8.3-fpm-bookworm

ARG MEDIAWIKI_MAJOR=1.47
ARG MEDIAWIKI_VERSION=1.47.1
ARG MEDIAWIKI_BRANCH=REL1_47

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    diffutils \
    git \
    libcurl4-openssl-dev \
    libfreetype6-dev \
    libicu-dev \
    libjpeg62-turbo-dev \
    liblua5.1-0-dev \
    libonig-dev \
    libpng-dev \
    libwebp-dev \
    libxml2-dev \
    libzip-dev \
    lua5.1 \
    nginx \
    openssl \
    pkg-config \
    python3 \
    unzip \
    && docker-php-ext-configure gd --with-freetype --with-jpeg --with-webp \
    && docker-php-ext-install -j"$(nproc)" \
        bcmath \
        calendar \
        gd \
        intl \
        mbstring \
        mysqli \
        opcache \
        pdo_mysql \
        xml \
        zip \
    && pecl install apcu redis luasandbox \
    && docker-php-ext-enable apcu redis luasandbox \
    && rm -rf /var/lib/apt/lists/* /tmp/pear

COPY --from=composer:2 /usr/bin/composer /usr/bin/composer

# Download and extract MediaWiki full release (includes bundled skins & core extensions)
RUN mkdir -p /var/www/html/w \
    && curl -fsSL "https://releases.wikimedia.org/mediawiki/${MEDIAWIKI_MAJOR}/mediawiki-${MEDIAWIKI_VERSION}.tar.gz" \
       | tar -xz --strip-components=1 -C /var/www/html/w

# Install extra Wikipedia parser & CirrusSearch extensions matching REL1_47
RUN set -eux; \
    for ext in Elastica CirrusSearch TemplateData LabeledSectionTransclusion; do \
        if [ ! -d "/var/www/html/w/extensions/${ext}" ]; then \
            git clone --depth 1 --branch "${MEDIAWIKI_BRANCH}" \
                "https://github.com/wikimedia/mediawiki-extensions-${ext}.git" \
                "/var/www/html/w/extensions/${ext}"; \
        fi; \
    done; \
    composer install --no-dev --optimize-autoloader --no-interaction \
        --working-dir=/var/www/html/w/extensions/Elastica; \
    composer install --no-dev --optimize-autoloader --no-interaction \
        --working-dir=/var/www/html/w/extensions/CirrusSearch

# Install our offline compatibility extension (<math>/<chem>, mw.wikibase Lua fallback, popularity_score mapping)
COPY docker/mediawiki/OfflineWikipediaCompat /var/www/html/w/extensions/OfflineWikipediaCompat

# PHP, PHP-FPM, Nginx, and MediaWiki configuration
COPY docker/mediawiki/php-wiki.ini /usr/local/etc/php/conf.d/99-wiki.ini
COPY docker/mediawiki/www.conf /usr/local/etc/php-fpm.d/zz-wiki.conf
RUN rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf \
    && mkdir -p /etc/nginx/snippets /etc/mediawiki
COPY docker/nginx/mediawiki-routes.conf /etc/nginx/snippets/mediawiki-routes.conf
COPY docker/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY docker/mediawiki/LocalSettings.docker.php /etc/mediawiki/LocalSettings.docker.php
COPY docker/mediawiki/entrypoint.sh /usr/local/bin/wiki-entrypoint.sh
COPY docker/mediawiki/healthcheck.sh /usr/local/bin/wiki-healthcheck.sh
RUN chmod +x /usr/local/bin/wiki-entrypoint.sh /usr/local/bin/wiki-healthcheck.sh \
    && mkdir -p /var/www/html/w/cache \
    && chown -R www-data:www-data /var/www/html/w/cache /var/www/html/w/images

EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/wiki-entrypoint.sh"]
