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
		// Wikidata parser functions: return empty string so templates fall back cleanly
		// instead of leaking literal "{{#property:...}}" into rendered HTML.
		$parser->setFunctionHook( 'property', [ self::class, 'renderEmptyFunction' ] );
		$parser->setFunctionHook( 'statements', [ self::class, 'renderEmptyFunction' ] );
		$parser->setFunctionHook( 'commaseparatedlist', [ self::class, 'renderCommaSeparatedList' ] );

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

	public static function renderMathTag( ?string $input, array $args, Parser $parser, PPFrame $frame ): string {
		$tex = trim( (string)$input );
		if ( $tex === '' ) {
			return '';
		}
		$display = strtolower( trim( (string)( $args['display'] ?? '' ) ) );
		if ( $display === 'inline' ) {
			$wrapped = '{\textstyle ' . $tex . '}';
		} else {
			$wrapped = '{\displaystyle ' . $tex . '}';
		}
		$altEsc = htmlspecialchars( $wrapped, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8' );
		$visEsc = htmlspecialchars( $tex, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8' );
		$cls = $display === 'block' ? 'mwe-math-element mwe-math-element-block' : 'mwe-math-element mwe-math-element-inline';
		return '<span class="' . $cls . '">'
			. '<img class="mwe-math-fallback-image-inline" style="display:none" alt="' . $altEsc . '" />'
			. '<code class="mwe-math-offline-tex">' . $visEsc . '</code>'
			. '</span>';
	}

	public static function renderChemTag( ?string $input, array $args, Parser $parser, PPFrame $frame ): string {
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
