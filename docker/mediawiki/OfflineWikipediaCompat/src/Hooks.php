<?php

namespace MediaWiki\Extension\OfflineWikipediaCompat;

use MediaWiki\Parser\Parser;
use MediaWiki\Parser\PPFrame;
use MediaWiki\Search\SearchIndexField;
use SearchEngine;

class Hooks {

	public static function onSearchIndexFields( array &$fields, SearchEngine $engine ): void {
		// Register popularity_score (used by CirrusSearch's 'wsum_inclinks_pv' live-Wikipedia
		// rescore profile; normally added by Extension:WikimediaEvents on WMF production)
		// and wikibase_item (present in Wikimedia's CirrusSearch OpenSearch dumps).
		if ( !isset( $fields['popularity_score'] ) ) {
			$fields['popularity_score'] = $engine->makeSearchFieldMapping(
				'popularity_score',
				SearchIndexField::INDEX_TYPE_NUMBER
			);
		}
		if ( !isset( $fields['wikibase_item'] ) ) {
			$fields['wikibase_item'] = $engine->makeSearchFieldMapping(
				'wikibase_item',
				SearchIndexField::INDEX_TYPE_KEYWORD
			);
		}
	}

	public static function onParserFirstCallInit( Parser $parser ): void {
		// Wikidata & WMF extension parser functions: return empty string so templates fall back
		// cleanly instead of leaking literal "{{#property:...}}", "Template:SHORTDESC:", or
		// Lua "#coordinates was not found" errors into rendered HTML.
		$parser->setFunctionHook( 'property', [ self::class, 'renderEmptyFunction' ] );
		$parser->setFunctionHook( 'statements', [ self::class, 'renderEmptyFunction' ] );
		$parser->setFunctionHook( 'commaseparatedlist', [ self::class, 'renderCommaSeparatedList' ] );
		$parser->setFunctionHook( 'shortdesc', [ self::class, 'renderEmptyFunction' ], Parser::SFH_NO_HASH );
		$parser->setFunctionHook( 'coordinates', [ self::class, 'renderEmptyFunction' ] );
		$parser->setFunctionHook( 'assessment', [ self::class, 'renderEmptyFunction' ] );

		// Offline deterministic <math>, <chem>, and <ce>:
		// Emits the exact <span class="mwe-math-element"><img alt="{\displaystyle ...}"/></span>
		// DOM shape that live en.wikipedia.org and render_article_markdown.py expect,
		// with zero external network / Mathoid dependency.
		$parser->setHook( 'math', [ self::class, 'renderMathTag' ] );
		$parser->setHook( 'chem', [ self::class, 'renderChemTag' ] );
		$parser->setHook( 'ce', [ self::class, 'renderChemTag' ] );

		// Media/external-service tags not needed in text-only offline mirrors:
		foreach ( [ 'mapframe', 'maplink', 'graph', 'timeline', 'hiero', 'score' ] as $tag ) {
			$parser->setHook( $tag, [ self::class, 'renderEmptyTag' ] );
		}
	}

	public static function onScribuntoExternalLibraries( string $engine, array &$extraLibraries ): void {
		if ( $engine === 'lua' ) {
			$extraLibraries['mw.wikibase'] = [
				'class' => WikibaseLuaLibrary::class,
				'deferLoad' => false,
			];
		}
	}

	public static function renderEmptyFunction( Parser $parser, ...$args ): string {
		return '';
	}

	public static function renderCommaSeparatedList( Parser $parser, ...$args ): string {
		$items = [];
		foreach ( $args as $arg ) {
			$trimmed = trim( (string)$arg );
			if ( $trimmed !== '' ) {
				$items[] = $trimmed;
			}
		}
		return implode( ', ', $items );
	}

	public static function onParserAfterTidy( Parser $parser, string &$text ): void {
		// Text-only offline mirrors do not store Wikimedia Commons .ogg/.wav files, causing
		// Module:IPA to emit inline <strong class="error">Audio file "..." not found</strong>.
		if ( str_contains( $text, 'Audio file ' ) ) {
			$text = (string)preg_replace(
				'/<strong class="error">Audio file (?:"[^"]*"|&quot;[^&]*&quot;) not found<\/strong>/',
				'',
				$text
			);
		}
	}

	public static function renderMathTag( ?string $input, array $args, Parser $parser, PPFrame $frame ): array|string {
		$tex = trim( (string)$input );
		if ( $tex === '' ) {
			return '';
		}
		// Collapse raw newlines and return markerType 'nowiki' so multi-line <math> blocks
		// inside ':'-indented lists are never split across <dd>/<p> tags by BlockLevelPass.
		$texSingleLine = (string)preg_replace( '/\s*\r?\n\s*/', ' ', $tex );
		$display = strtolower( trim( (string)( $args['display'] ?? '' ) ) );
		if ( $display === 'inline' ) {
			$wrapped = '{\textstyle ' . $texSingleLine . '}';
		} else {
			$wrapped = '{\displaystyle ' . $texSingleLine . '}';
		}
		$altEsc = htmlspecialchars( $wrapped, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8' );
		$visEsc = htmlspecialchars( $texSingleLine, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8' );
		$cls = $display === 'block' ? 'mwe-math-element mwe-math-element-block' : 'mwe-math-element mwe-math-element-inline';
		$html = '<span class="' . $cls . '">'
			. '<img class="mwe-math-fallback-image-inline" style="display:none" alt="' . $altEsc . '" />'
			. '<code class="mwe-math-offline-tex">' . $visEsc . '</code>'
			. '</span>';
		return [ $html, 'markerType' => 'nowiki' ];
	}

	public static function renderChemTag( ?string $input, array $args, Parser $parser, PPFrame $frame ): array|string {
		$chem = trim( (string)$input );
		if ( $chem === '' ) {
			return '';
		}
		return self::renderMathTag( '\ce{' . $chem . '}', $args, $parser, $frame );
	}

	public static function renderEmptyTag( ?string $input, array $args, Parser $parser, PPFrame $frame ): string {
		return '';
	}
}
