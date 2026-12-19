-- Offline graceful no-op stub for mw.wikibase (WikibaseClient Lua API).
-- Allows Wikipedia Lua modules (Module:Infobox, Module:Coord, Module:Wikidata,
-- Module:WikidataIB, Module:Authority control, etc.) to run cleanly without
-- throwing Lua nil-indexing errors when no local Wikidata repository exists.

local wikibase = {}
local util = require 'libraryUtil'

function wikibase.setupInterface()
	wikibase.setupInterface = nil

	mw = mw or {}
	mw.wikibase = wikibase
	package.loaded['mw.wikibase'] = wikibase
	package.loaded['mw.wikibase.entity'] = wikibase.entity

	-- Offline stubs for WMF-specific mw.ext.* Lua libraries (e.g. Module:Effective_protection_level)
	mw.ext = mw.ext or {}
	mw.ext.TitleBlacklist = mw.ext.TitleBlacklist or {
		test = function()
			return nil
		end,
	}
	mw.ext.FlaggedRevs = mw.ext.FlaggedRevs or {
		getStabilitySettings = function()
			return nil
		end,
	}
	mw.ext.data = mw.ext.data or {
		get = function()
			return false
		end,
	}
end

wikibase.entity = {}

function wikibase.getEntity( id )
	return nil
end

function wikibase.getEntityObject( id )
	return nil
end

function wikibase.getEntityIdForCurrentPage()
	return nil
end

function wikibase.getEntityIdForTitle( pageTitle, globalSiteId )
	return nil
end

function wikibase.getEntityUrl( id )
	return nil
end

function wikibase.getLabel( id )
	return nil
end

function wikibase.getLabelWithLang( id )
	return nil, nil
end

function wikibase.getLabelByLang( id, languageCode )
	return nil
end

function wikibase.getDescription( id )
	return nil
end

function wikibase.getDescriptionWithLang( id )
	return nil, nil
end

function wikibase.getDescriptionByLang( id, languageCode )
	return nil
end

function wikibase.getSitelink( itemId, globalSiteId )
	return nil
end

function wikibase.isValidEntityId( entityIdSerialization )
	if type( entityIdSerialization ) ~= 'string' then
		return false
	end
	return string.match( entityIdSerialization, '^[QP]%d+$' ) ~= nil
end

function wikibase.entityExists( id )
	return false
end

function wikibase.renderSnak( snak )
	return ''
end

function wikibase.formatValue( snak )
	return ''
end

function wikibase.renderSnaks( snaks )
	return ''
end

function wikibase.formatValues( snaks )
	return ''
end

function wikibase.resolvePropertyId( propertyLabelOrId )
	return nil
end

function wikibase.orderProperties( propertyIds )
	if type( propertyIds ) == 'table' then
		return propertyIds
	end
	return {}
end

function wikibase.getPropertyOrder()
	return {}
end

function wikibase.getBestStatements( entityId, propertyId )
	return {}
end

function wikibase.getAllStatements( entityId, propertyId )
	return {}
end

function wikibase.getGlobalSiteId()
	return 'enwiki'
end

function wikibase.getBadges( itemId, globalSiteId )
	return {}
end

function wikibase.getReferencedEntityId( fromEntityId, propertyId, toIds )
	return nil
end

return wikibase
