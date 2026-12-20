<?php
// Offline English Wikipedia configuration for MediaWiki 1.47 + CirrusSearch (OpenSearch)

if ( !defined( 'MEDIAWIKI' ) ) {
	exit;
}

$wgSitename = "Wikipedia";
$wgMetaNamespace = "Wikipedia";
$wgMetaNamespaceTalk = "Wikipedia_talk";

$wgScriptPath = "/w";
$wgArticlePath = "/wiki/$1";
$wgResourceBasePath = $wgScriptPath;

$wikiTlsEnabled = filter_var( getenv( 'WIKI_TLS_ENABLED' ) ?: 'false', FILTER_VALIDATE_BOOLEAN );
$wikiDefaultPort = getenv( 'WIKI_PORT' ) ?: ( getenv( 'WIKI_HTTP_PORT' ) ?: ( $wikiTlsEnabled ? '8443' : '8080' ) );
$wikiDefaultScheme = $wikiTlsEnabled ? 'https' : 'http';
$wgServer = getenv( 'WIKI_SERVER' ) ?: "{$wikiDefaultScheme}://localhost:{$wikiDefaultPort}";

// Preserve client host:port across localhost, machine hostname, and LAN IPs
// while keeping Nginx's normalized $host validation against malformed Host headers.
if ( PHP_SAPI !== 'cli' && !empty( $_SERVER['HTTP_HOST'] ) ) {
	$safeHost = $_SERVER['HTTP_HOST'];
	if ( preg_match( '/^(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])$/', $safeHost ) ) {
		$reqScheme = ( ( $_SERVER['HTTPS'] ?? '' ) === 'on' || $wikiTlsEnabled ) ? 'https' : 'http';
		$rawHostHeader = $_SERVER['HTTP_X_REQUEST_HOST'] ?? '';
		if ( strcasecmp( $rawHostHeader, $safeHost ) === 0 ) {
			$portSuffix = '';
		} elseif (
			preg_match( '/^(.+):([1-9][0-9]{0,4})$/', $rawHostHeader, $m ) &&
			strcasecmp( $m[1], $safeHost ) === 0
		) {
			$portSuffix = ':' . $m[2];
		} elseif (
			( $reqScheme === 'https' && $wikiDefaultPort === '443' ) ||
			( $reqScheme === 'http' && $wikiDefaultPort === '80' )
		) {
			$portSuffix = '';
		} else {
			$portSuffix = ":{$wikiDefaultPort}";
		}
		$wgServer = "{$reqScheme}://{$safeHost}{$portSuffix}";
	}
}
$wgCookieSecure = 'detect';

$wgLanguageCode = "en";
$wgLocaltimezone = "UTC";

// Database
$wgDBtype = "mysql";
$wgDBserver = getenv( 'MW_DB_HOST' ) ?: "mariadb";
$wgDBname = getenv( 'MYSQL_DATABASE' ) ?: "wikipedia";
$wgDBuser = getenv( 'MYSQL_USER' ) ?: "wiki";
$wgDBpassword = getenv( 'MYSQL_PASSWORD' ) ?: "wiki_local_pass";
$wgDBprefix = "";
$wgDBTableOptions = "ENGINE=InnoDB, DEFAULT CHARSET=binary";

// Secret key (offline read-only/local mirror)
$wgSecretKey = getenv( 'MW_SECRET_KEY' ) ?: "3f5e7a9c1b2d4e6f8091a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f7";
$wgUpgradeKey = "offlinewikiupgrade1";

// Strictly offline: zero external network calls during article rendering
$wgEnableEmail = false;
$wgEnableUserEmail = false;
$wgPingback = false;
$wgEnableUploads = false;
$wgUseInstantCommons = false;
$wgAllowExternalImages = false;

// Zero rate limits for local high-concurrency LLM / markdown rendering pipelines
$wgRateLimits = [];
$wgAPIMaxResultSize = 67108864;

// Redis + APCu caching
$wgObjectCaches['redis'] = [
	'class' => 'RedisBagOStuff',
	'servers' => [ getenv( 'REDIS_ADDR' ) ?: 'redis:6379' ],
	'persistent' => true,
];
$wgMainCacheType = 'redis';
$wgParserCacheType = 'redis';
$wgSessionCacheType = 'redis';
$wgLanguageConverterCacheType = CACHE_ACCEL;

// English Wikipedia custom namespaces (matching enwiki <siteinfo> dump)
$wgExtraNamespaces[100] = "Portal";
$wgExtraNamespaces[101] = "Portal_talk";
$wgExtraNamespaces[118] = "Draft";
$wgExtraNamespaces[119] = "Draft_talk";
$wgExtraNamespaces[126] = "MOS";
$wgExtraNamespaces[127] = "MOS_talk";
$wgExtraNamespaces[710] = "TimedText";
$wgExtraNamespaces[711] = "TimedText_talk";
$wgExtraNamespaces[1728] = "Event";
$wgExtraNamespaces[1729] = "Event_talk";

$wgNamespaceAliases['WP'] = NS_PROJECT;
$wgNamespaceAliases['WT'] = NS_PROJECT_TALK;
$wgNamespaceAliases['Image'] = NS_FILE;
$wgNamespaceAliases['Image_talk'] = NS_FILE_TALK;

$wgContentNamespaces = [ NS_MAIN ];

// Skins
wfLoadSkin( 'Vector' );
wfLoadSkin( 'MonoBook' );
if ( is_dir( "$IP/skins/Timeless" ) ) {
	wfLoadSkin( 'Timeless' );
}
if ( is_dir( "$IP/skins/MinervaNeue" ) ) {
	wfLoadSkin( 'MinervaNeue' );
}
$wgDefaultSkin = "vector-2022";

// Core Wikipedia formatting, parser, & Lua extensions
$optionalExtensions = [
	'Cite',
	'CiteThisPage',
	'ParserFunctions',
	'Scribunto',
	'TemplateStyles',
	'TemplateData',
	'LabeledSectionTransclusion',
	'Poem',
	'SyntaxHighlight_GeSHi',
	'ImageMap',
	'InputBox',
	'Interwiki',
	'Gadgets',
	'CategoryTree',
	'WikiEditor',
	'TextExtracts',
];
foreach ( $optionalExtensions as $ext ) {
	if ( file_exists( "$IP/extensions/$ext/extension.json" ) ) {
		wfLoadExtension( $ext );
	}
}

// Offline Wikipedia shims (<math>/<chem> TeX spans, mw.wikibase Lua fallback, {{#property:}}, popularity_score field)
wfLoadExtension( 'OfflineWikipediaCompat' );

// Enable WMF Cite sub-referencing (<ref name="..." details="..." />)
$wgCiteSubReferencing = true;

// Parser & Scribunto limits matched to English Wikipedia production
// Use the classic PHP parser (matching en.wikipedia.org/w/api.php?action=parse DOM expected by render_article_markdown.py)
$wgUseParsoidParser = false;
$wgPFEnableStringFunctions = true;
$wgExpensiveParserFunctionLimit = 500;
$wgMaxArticleSize = 4096;
$wgMaxPPNodeCount = 1500000;
$wgMaxPPExpandDepth = 50;
$wgMaxTemplateDepth = 50;

$wgScribuntoDefaultEngine = 'luasandbox';
$wgScribuntoEngineConf['luasandbox']['memoryLimit'] = 52428800; // 50 MB (WMF production)
$wgScribuntoEngineConf['luasandbox']['cpuLimit'] = 10;          // 10s (WMF production)
$wgScribuntoUseGeSHi = true;

// CirrusSearch + OpenSearch (using Wikimedia's pre-built CirrusSearch index dump)
wfLoadExtension( 'Elastica' );
wfLoadExtension( 'CirrusSearch' );

$wgSearchType = 'CirrusSearch';
$wgCirrusSearchServers = [
	[
		'host' => getenv( 'OPENSEARCH_HOST' ) ?: 'opensearch',
		'port' => (int)( getenv( 'OPENSEARCH_INTERNAL_PORT' ) ?: 9200 ),
	],
];
$wgCirrusSearchUseIcuFolding = 'default';
$wgCirrusSearchUseIcuTokenizer = 'default';
$wgCirrusSearchNaturalTitleSort = [
	'build' => true,
	'use' => true,
];
$wgCirrusSearchWikimediaExtraPlugin = [
	'regex' => [ 'build', 'use' ],
	'token_count_router' => true,
];
$wgCirrusSearchWeightedTags = [
	'build' => true,
	'use' => true,
	'max_score' => 1000,
];

// Live-Wikipedia ranking profile: phrase rescore + incoming_links + popularity_score (pageviews)
$wgCirrusSearchRescoreProfile = 'wsum_inclinks_pv';

// Generous shard/client search timeouts so cold-cache mechanical HDD or SBC queries never silently return []
$wgCirrusSearchSearchShardTimeout = [
	'default' => '60s',
	'comp_suggest' => '60s',
	'prefix' => '60s',
	'regex' => '120s',
];
$wgCirrusSearchClientSideSearchTimeout = [
	'default' => 120,
	'comp_suggest' => 120,
	'prefix' => 120,
	'regex' => 240,
];

// Prevent background job queue from re-indexing on read/import (index is loaded from CirrusSearch dumps)
$wgDisableSearchUpdate = ( getenv( 'MW_DISABLE_SEARCH_UPDATE' ) ?: '1' ) === '1';
$wgJobRunRate = 0;
